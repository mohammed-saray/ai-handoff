"""Regressions for the second independent review of 0.2.0. Synthetic fixtures only."""
import errno
import io
import json
import os
import contextlib
import unittest
from pathlib import Path
from unittest import mock

from ai_handoff import cli, core

from test_privacy_resume import Base, claude_row, codex_cwd, codex_msg

LONE = "\ud800"  # json.dumps writes it as an escape, exactly like a damaged session log


class CodexContextTests(Base):
    def requests(self, rows):
        self.codex_log(rows)
        return core.recent_requests(self.root).get("codex", [])

    def test_conflicting_cwd_resets_until_fresh_trusted_context(self):
        other = str(self.base / "b")
        conflicts = [
            {"type": "event_msg", "payload": {"type": "user_message", "message": "b", "cwd": other}},
            {"type": "response_item", "payload": {"cwd": other}},
            {"type": "event_msg", "cwd": other, "payload": {"type": "token_count"}},
        ]
        for conflict in conflicts:
            rows = [codex_cwd(self.root), codex_msg("a"), conflict, codex_msg("leak"),
                    codex_cwd(self.root), codex_msg("a again")]
            self.assertEqual(self.requests(rows), ["a", "a again"], conflict)

    def test_structurally_malformed_record_resets(self):
        for bad in ({"type": "turn_context", "payload": "x"}, {"type": "event_msg"}, {"payload": {}},
                    {"type": 5, "payload": {}},
                    {"type": "event_msg", "payload": {"type": "user_message", "message": 7}}):
            self.assertEqual(self.requests([codex_cwd(self.root), bad, codex_msg("leak")]), [], bad)


class ArgumentTests(Base):
    def test_abbreviated_options_are_rejected_and_read_no_logs(self):
        for args in (["create", "--i"], ["create", "--include"], ["--include-log"], ["create", "--no"],
                     ["list", "--di", "."], ["resume", "--di", "."], ["prompt", "f", "--t", "any"]):
            with mock.patch.object(cli, "recent_requests", side_effect=AssertionError("logs read")):
                with self.assertRaises(SystemExit, msg=args) as caught:
                    self.cli(*args)
            self.assertEqual(caught.exception.code, 2, args)


class DetectCommandTests(Base):
    FILES = {"package.json": '{"scripts": {"test": "x"}}', "pyproject.toml": "[tool.pytest]\n",
             "Makefile": "test:\n\techo\n"}

    def test_symlinks_leaving_the_project_are_not_read(self):
        outside = self.base / "outside"
        outside.mkdir()
        for name, text in self.FILES.items():
            (outside / name).write_text(text, encoding="utf-8")
            self.symlink(self.root / name, outside / name)
        self.assertEqual(core.detect_commands(self.root), [])

    def test_oversized_and_non_regular_files_are_skipped(self):
        for name, text in self.FILES.items():
            (self.root / name).write_text(text + " " * core.PROJECT_FILE_MAX_BYTES, encoding="utf-8")
        self.assertEqual(core.detect_commands(self.root), [])
        for name in self.FILES:
            (self.root / name).unlink()
            (self.root / name).mkdir()
        self.assertEqual(core.detect_commands(self.root), [])

    def test_unreadable_files_are_skipped(self):
        for name, text in self.FILES.items():
            (self.root / name).write_text(text, encoding="utf-8")
        denied = PermissionError("denied")
        with mock.patch.object(Path, "open", side_effect=denied), \
                mock.patch.object(Path, "read_text", side_effect=denied):
            self.assertEqual(core.detect_commands(self.root), [])


class SurrogateTests(Base):
    def setUp(self):
        super().setUp()
        self.claude_log([claude_row("claude " + LONE + " text", self.root)])
        self.codex_log([codex_cwd(self.root), codex_msg("codex " + LONE + " text")])

    def test_both_sources_are_normalized(self):
        found = core.recent_requests(self.root)
        self.assertEqual(found, {"claude": ["claude ? text"], "codex": ["codex ? text"]})

    def test_stdout_and_file_output(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="utf-8")
        with contextlib.redirect_stdout(stream):
            self.assertEqual(cli.main(["--dir", str(self.root), "--include-logs", "--stdout"]), 0)
            stream.flush()
        self.assertIn(b"codex ? text", raw.getvalue())
        self.assertEqual(self.cli("--dir", str(self.root), "--include-logs", "--notes", "n" + LONE)[0], 0)
        self.assertIn("claude ? text", self.handoffs()[0].read_text(encoding="utf-8"))


class WriteSafetyTests(Base):
    def no_links(self, code=errno.EPERM):
        return mock.patch.object(os, "link", side_effect=OSError(code, "link failed"))

    def test_fallback_never_exposes_a_partial_handoff(self):
        seen, real = [], core.list_handoffs
        real_open = Path.open
        builtin_open = open

        class Spy:
            def __init__(spy, fh):
                spy.fh = fh

            def write(spy, data):
                spy.fh.write(data[:len(data) // 2 or 1])
                spy.fh.flush()
                seen.append(real(self.root))  # a concurrent resume in the middle of the write
                spy.fh.write(data[len(data) // 2 or 1:])

            def __getattr__(spy, name):
                return getattr(spy.fh, name)

            def __enter__(spy):
                return spy

            def __exit__(spy, *exc):
                spy.fh.close()

        def spying_open(path, mode="r", *args, **kwargs):
            fh = builtin_open(path, mode, *args, **kwargs)
            return Spy(fh) if mode == "xb" and str(path).endswith(".md") else fh

        with self.no_links(), mock.patch.object(cli, "open", spying_open, create=True):
            self.assertEqual(self.cli("--goal", "g", "--dir", str(self.root))[0], 0)
        self.assertTrue(seen)
        self.assertEqual([s for s in seen if s], [], "partial file was visible")
        self.assertEqual(len(real(self.root)), 1)
        self.assertTrue(self.handoffs()[0].read_bytes().startswith(b"# Handoff"))

    def test_other_link_errors_fail_closed(self):
        for code in (errno.ENOSPC, errno.EIO, errno.EROFS):
            with self.no_links(code):
                status, out, err = self.cli("--goal", "g", "--dir", str(self.root))
            self.assertEqual(status, 2, code)
            self.assertIn("cannot write", err)
            self.assertNotIn("handoff written", out)
            self.assertEqual(self.handoffs(), [])

    def swap_to_outside(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "docs").mkdir()
        self.symlink(self.root / "docs" / "handoffs", outside)
        return outside

    def test_directory_swapped_after_the_first_check(self):
        real = cli.render

        def swap(*args, **kwargs):
            self.outside = self.swap_to_outside()
            return real(*args, **kwargs)

        with mock.patch.object(cli, "render", side_effect=swap):
            code, _, err = self.cli("--goal", "g", "--dir", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("outside the project", err)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_directory_swapped_during_mkdir(self):
        outside = self.base / "outside"
        outside.mkdir()
        real = Path.mkdir
        target = self.root / "docs" / "handoffs"

        def swap(path, *args, **kwargs):
            if path == target:
                real(target.parent, exist_ok=True)
                self.symlink(target, outside)
                return None
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", swap):
            code, _, err = self.cli("--goal", "g", "--dir", str(self.root))
        self.assertEqual(code, 2)
        self.assertEqual(list(outside.iterdir()), [])


class ListingRaceTests(Base):
    def make(self, name, step):
        p = self.root / "docs" / "handoffs" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Handoff\n\n## Next steps\n\n" + step + "\n", encoding="utf-8")

    def test_file_disappearing_during_list_and_resume(self):
        real = core._read_handoff

        def read_then_delete(path):
            result = real(path)
            if path.name == "gone.md" and path.exists():
                path.unlink()
            return result

        for command in ("list", "resume"):
            self.make("gone.md", "going")
            self.make("kept.md", "stays")
            with mock.patch.object(core, "_read_handoff", side_effect=read_then_delete):
                self.assertEqual(self.cli(command, "--dir", str(self.root))[0], 0, command)

    def test_unreadable_file_is_skipped(self):
        self.make("locked.md", "secret step")
        self.make("kept.md", "stays")
        real = Path.open

        def deny(path, *args, **kwargs):
            if path.name == "locked.md":
                raise PermissionError("denied")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "open", deny):
            code, out, _ = self.cli("list", "--dir", str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("kept.md", out)
        self.assertNotIn("locked.md", out)


class SizeLimitTests(Base):
    def test_multilingual_size_limit_is_counted_in_utf8_bytes(self):
        big = self.base / "big.txt"
        big.write_text("مرحبا " * (core.HANDOFF_MAX_BYTES // 8), encoding="utf-8")
        self.assertLess(len(big.read_text(encoding="utf-8")), core.HANDOFF_MAX_BYTES)
        code, out, err = self.cli("--notes", str(big), "--dir", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("too large", err)
        self.assertEqual(self.handoffs(), [])
        code, _, err = self.cli("--notes", str(big), "--dir", str(self.root), "--out", str(self.base / "o.md"))
        self.assertEqual(code, 0)
        self.assertIn("warning", err)
        small = self.base / "small.txt"
        small.write_text("مرحبا 你好 " * 1000, encoding="utf-8")
        self.assertEqual(self.cli("--notes", str(small), "--dir", str(self.root))[0], 0)
        self.assertIn("latest", self.cli("resume", "--dir", str(self.root))[1].lower())


if __name__ == "__main__":
    unittest.main()
