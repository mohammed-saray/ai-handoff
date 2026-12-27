"""Regression tests for 0.2.0: privacy by default, safe writes, resume. Synthetic fixtures only."""
import contextlib
import io
import json
import os
import re
import tempfile
import subprocess
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from ai_handoff import __version__, cli, core


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")


def claude_row(text, cwd=None):
    row = {"type": "user", "message": {"role": "user", "content": text}}
    if cwd:
        row["cwd"] = str(cwd)
    return row


def codex_cwd(cwd, kind="turn_context"):
    return {"type": kind, "payload": {"cwd": str(cwd)}}


def codex_msg(text):
    return {"type": "event_msg", "payload": {"type": "user_message", "message": text}}


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 2, 3, 4, tzinfo=tz)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.base = base
        self.root = base / "my-app"
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        # never touch the real home directory or real agent logs
        for p in (mock.patch.object(Path, "home", return_value=self.home),
                  mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")})):
            p.start()
            self.addCleanup(p.stop)

    def claude_log(self, rows):
        d = self.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.root))
        jsonl(d / "s.jsonl", rows)

    def codex_log(self, rows):
        jsonl(self.home / ".codex" / "sessions" / "r.jsonl", rows)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def handoffs(self):
        return sorted((self.root / "docs" / "handoffs").glob("*"))

    def symlink(self, link, target):
        try:
            os.symlink(target, link, target_is_directory=Path(target).is_dir())
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")


class LogPrivacyTests(Base):
    def setUp(self):
        super().setUp()
        self.claude_log([claude_row("synthetic claude request", self.root)])
        self.codex_log([codex_cwd(self.root, "session_meta"), codex_msg("synthetic codex request")])

    def test_default_does_not_read_logs(self):
        with mock.patch.object(cli, "recent_requests", side_effect=AssertionError("logs were read")):
            code, out, _ = self.cli("--goal", "g", "--dir", str(self.root), "--stdout")
        self.assertEqual(code, 0)
        self.assertNotIn("synthetic", out)

    def test_include_logs_opts_in(self):
        code, out, _ = self.cli("--goal", "g", "--dir", str(self.root), "--stdout", "--include-logs")
        self.assertEqual(code, 0)
        self.assertIn("synthetic claude request", out)
        self.assertIn("synthetic codex request", out)

    def test_no_logs_still_accepted_and_wins(self):
        for extra in (["--no-logs"], ["--include-logs", "--no-logs"]):
            code, out, _ = self.cli("--dir", str(self.root), "--stdout", *extra)
            self.assertEqual(code, 0)
            self.assertNotIn("synthetic", out)

    def test_claude_logs_from_a_colliding_project_are_skipped(self):
        # "my-app" and "my_app" map to the same Claude project directory name
        self.claude_log([claude_row("other project secret plan", self.base / "my_app"),
                         claude_row("mine", self.root / "src")])
        self.assertEqual(core.recent_requests(self.root)["claude"], ["mine"])

    def test_codex_messages_after_switching_project_are_skipped(self):
        other = self.base / "other"
        self.codex_log([codex_msg("before any cwd"), codex_cwd(self.root, "session_meta"), codex_msg("mine"),
                        codex_cwd(other), codex_msg("theirs"), codex_cwd(self.root), codex_msg("mine again")])
        self.assertEqual(core.recent_requests(self.root)["codex"], ["mine", "mine again"])

    def test_log_capture_reads_only_a_bounded_tail(self):
        self.claude_log([claude_row("very old", self.root),
                         {"type": "assistant", "pad": "x" * core.LOG_TAIL_BYTES},
                         claude_row("recent", self.root)])
        self.assertEqual(core.recent_requests(self.root)["claude"], ["recent"])

    def test_secrets_are_redacted(self):
        # assembled at runtime so secret scanners don't flag the fixtures
        secrets = [
            "sk-" + "ant-api03-" + "A1b2" * 8,
            "ghp_" + "a1B2" * 9,
            "AKIA" + "ABCDEFGH12345678",
            "AIza" + "Sy0123456789" * 3,
            "eyJ" + "hbGciOi.eyJzdWIiOi.c2lnbmF0dXJl",
            "hunter2hunter2",
            "s3cretvalue",
            "tok.en-value123",
            "person@example.com",
            "MIIEfakekeybody",
        ]
        text = ("keys {0} {1} {2} {3} {4} password={5} postgres://admin:{6}@db/x "
                "Authorization: Bearer {7} mail {8} -----BEGIN RSA PRIVATE KEY-----\n{9}\n"
                "-----END RSA PRIVATE KEY----- keep this sentence").format(*secrets)
        self.claude_log([claude_row(text, self.root)])
        got = core.recent_requests(self.root)["claude"][0]
        for s in secrets:
            self.assertNotIn(s, got)
        self.assertIn("[REDACTED]", got)
        self.assertIn("keep this sentence", got)


    def test_ordinary_words_are_not_redacted(self):
        text = "improve basic functionality and pass the bearer certificates around"
        self.assertEqual(core.redact(text), text)


class SafeWriteTests(Base):
    def test_repeated_create_preserves_both(self):
        with mock.patch.object(cli, "datetime", FrozenDatetime):
            self.cli("--goal", "Ship", "--next", "first", "--dir", str(self.root))
            _, out, _ = self.cli("--goal", "Ship", "--next", "second", "--dir", str(self.root))
        names = [p.name for p in self.handoffs()]
        self.assertEqual(names, ["2026-01-02-0304-ship-2.md", "2026-01-02-0304-ship.md"])
        self.assertIn("second", self.handoffs()[0].read_text(encoding="utf-8"))
        self.assertIn("first", self.handoffs()[1].read_text(encoding="utf-8"))
        self.assertIn("2026-01-02-0304-ship-2.md", out)

    def test_existing_explicit_output_is_refused(self):
        target = self.root / "notes.md"
        target.write_text("user content", encoding="utf-8")
        code, out, err = self.cli("--goal", "g", "--dir", str(self.root), "--out", str(target))
        self.assertNotEqual(code, 0)
        self.assertIn("already exists", err)
        self.assertNotIn("handoff written", out)
        self.assertEqual(target.read_text(encoding="utf-8"), "user content")

    def test_new_explicit_output_works_without_leftovers(self):
        target = self.root / "out" / "h.md"
        code, _, _ = self.cli("--goal", "g", "--dir", str(self.root), "--out", str(target))
        self.assertEqual(code, 0)
        self.assertEqual([p.name for p in target.parent.iterdir()], ["h.md"])

    def test_filesystem_without_hard_links_is_still_exclusive(self):
        target = self.root / "h.md"
        with mock.patch.object(os, "link", side_effect=OSError("no hard links")):
            self.assertEqual(self.cli("--dir", str(self.root), "--out", str(target))[0], 0)
            first = target.read_bytes()
            self.assertNotEqual(self.cli("-g", "new", "--dir", str(self.root), "--out", str(target))[0], 0)
        self.assertEqual(target.read_bytes(), first)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["h.md"])


class ResumeTests(Base):
    def handoff(self, name, body, mtime):
        p = self.root / "docs" / "handoffs" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        os.utime(p, (mtime, mtime))
        return p

    def test_resume_shows_newest(self):
        self.handoff("z-old.md", "# Handoff\n\n## Next steps\n\nold step\n", 1000)
        self.handoff("a-new.md", "# Handoff\n\n## Next steps\n\n- new step\n\n```sh\n## not a heading\n```\n"
                                 "### detail\nmore\n\n## Notes\n\nprivate note\n", 2000)
        code, out, _ = self.cli("resume", "--dir", str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("docs/handoffs/a-new.md", out)
        for part in ("- new step", "## not a heading", "### detail", "more"):
            self.assertIn(part, out)
        self.assertNotIn("old step", out)
        self.assertNotIn("private note", out)

    def test_resume_without_handoffs_or_next_steps(self):
        self.assertEqual(self.cli("resume", "--dir", str(self.root))[0], 1)
        self.handoff("x.md", "# Handoff\n", 1000)
        code, out, _ = self.cli("resume", "--dir", str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("no 'Next steps'", out)

    def test_resume_ignores_symlink_leaving_the_project(self):
        self.handoff("real.md", "# Handoff\n\n## Next steps\n\nsafe step\n", 1000)
        outside = self.base / "outside.md"
        outside.write_text("# Handoff\n\n## Next steps\n\noutside data\n", encoding="utf-8")
        self.symlink(self.root / "docs" / "handoffs" / "evil.md", outside)
        _, out, _ = self.cli("resume", "--dir", str(self.root))
        self.assertIn("safe step", out)
        self.assertNotIn("outside data", out)


class TodoScopeTests(Base):
    def test_todos_outside_root_are_skipped(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "s.py").write_text("# TODO: outside secret\n", encoding="utf-8")
        (self.root / "in.py").write_text("# TODO: inside\n", encoding="utf-8")
        self.assertEqual(core.todos(self.root, ["../outside/s.py", str(outside / "s.py"), "in.py"]),
                         ["in.py:1 TODO inside"])

    def test_todos_through_symlinks_are_skipped(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "s.py").write_text("# TODO: outside secret\n", encoding="utf-8")
        self.symlink(self.root / "file-link.py", outside / "s.py")
        self.symlink(self.root / "dir-link", outside)
        self.assertEqual(core.todos(self.root, ["file-link.py", "dir-link/s.py"]), [])


class HardeningTests(Base):
    def valid(self, name, step, mtime=1000):
        p = self.root / "docs" / "handoffs" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Handoff\n\n## Next steps\n\n" + step + "\n", encoding="utf-8")
        os.utime(p, (mtime, mtime))
        return p

    def test_default_output_refuses_symlinked_handoff_dir(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "docs").mkdir()
        self.symlink(self.root / "docs" / "handoffs", outside)
        code, _, err = self.cli("--goal", "g", "--dir", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("outside the project", err)
        self.assertEqual(list(outside.iterdir()), [])

    def test_resume_and_list_ignore_dirs_and_invalid_files(self):
        self.valid("good.md", "good step")
        d = self.root / "docs" / "handoffs"
        (d / "dir.md").mkdir()
        (d / "binary.md").write_bytes(b"\xff\xfe\x00junk")
        (d / "stray.md").write_text("just notes\n", encoding="utf-8")
        (d / "huge.md").write_text("# Handoff\n" + "x" * core.HANDOFF_MAX_BYTES, encoding="utf-8")
        for args in (["resume"], ["list"]):
            code, out, _ = self.cli(*args, "--dir", str(self.root))
            self.assertEqual(code, 0)
            self.assertIn("good.md", out)
            for bad in ("dir.md", "binary.md", "stray.md", "huge.md"):
                self.assertNotIn(bad, out)

    def test_equal_mtime_tie_is_broken_by_name(self):
        for name in ("t-10.md", "t.md", "t-2.md"):
            self.valid(name, name)
        _, out, _ = self.cli("list", "--dir", str(self.root))
        self.assertEqual([line.rsplit("/", 1)[1] for line in out.splitlines()], ["t-10.md", "t-2.md", "t.md"])

    def test_resume_never_executes_and_strips_control_characters(self):
        self.valid("x.md", "\x1b]0;title\x07run `rm -rf build`")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("executed")):
            code, out, _ = self.cli("resume", "--dir", str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("run `rm -rf build`", out)
        self.assertNotIn("\x1b", out)

    def test_malformed_log_records_are_skipped(self):
        d = self.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.root))
        jsonl(d / "s.jsonl", [[1], "x", 3, None,
                              {"type": "user", "cwd": str(self.root), "message": "str"},
                              {"type": "user", "cwd": str(self.root), "message": {"content": 5}},
                              {"type": "user", "cwd": str(self.root), "message": {"content": [{"type": "text", "text": 7}]}},
                              {"type": "user", "cwd": 9, "message": {"content": "bad cwd"}},
                              claude_row("no cwd is uncertain"),
                              claude_row("kept", self.root)])
        self.codex_log([[1], "x", {"payload": "str"}, codex_cwd(self.root), codex_msg("kept too")])
        self.assertEqual(core.recent_requests(self.root), {"claude": ["kept"], "codex": ["kept too"]})

    def test_codex_uncertain_context_is_skipped(self):
        d = self.home / ".codex" / "sessions" / "r.jsonl"
        d.parent.mkdir(parents=True)
        here, msg = json.dumps(codex_cwd(self.root)), json.dumps(codex_msg("uncertain"))
        tool = {"type": "response_item", "payload": {"cwd": str(self.root)}}
        for rows in ([here, "{broken turn_context", msg],
                     [here, json.dumps({"type": "turn_context", "payload": {}}), msg],
                     [json.dumps(tool), msg],
                     [here, json.dumps({"type": "event_msg", "payload": {
                         "type": "user_message", "message": "uncertain", "cwd": str(self.base)}})]):
            d.write_text("\n".join(rows), encoding="utf-8")
            self.assertEqual(core.recent_requests(self.root), {}, rows)

    def test_empty_codex_home_does_not_read_relative_sessions(self):
        jsonl(self.base / "sessions" / "r.jsonl", [codex_cwd(self.root), codex_msg("from ./sessions")])
        old = os.getcwd()
        os.chdir(self.base)
        try:
            for value in ("", "  "):
                with mock.patch.dict(os.environ, {"CODEX_HOME": value}):
                    self.assertEqual(core.recent_requests(self.root), {})
        finally:
            os.chdir(old)

    def test_secret_files_are_not_scanned_and_secrets_are_redacted(self):
        names = [".env", ".env.local", "server.pem", "id_rsa", "credentials.json", "secrets.yaml", ".npmrc"]
        for n in names:
            (self.root / n).write_text("# TODO: private value\n", encoding="utf-8")
        self.assertEqual(core.todos(self.root, names), [])
        token = "ghp_" + "a1B2" * 9
        (self.root / "a.py").write_text("# TODO: rotate " + token + "\n", encoding="utf-8")
        self.assertEqual(core.todos(self.root, ["a.py"]), ["a.py:1 TODO rotate [REDACTED]"])
        state = {"is_repo": True, "branch": "b", "head": "h", "changed": [], "log": "abc add " + token}
        self.assertNotIn(token, core.render(self.root, state=state))

    def test_malformed_package_json(self):
        for text in ("[1]", "null", '{"scripts": 5}', '{"scripts": "test build"}', "{broken"):
            (self.root / "package.json").write_text(text, encoding="utf-8")
            self.assertEqual(core.detect_commands(self.root), [], text)

    def test_clipboard_timeout_is_handled(self):
        def hang(cmd, **kwargs):
            self.assertIsNotNone(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with mock.patch.object(cli.shutil, "which", return_value="x"), \
                mock.patch.object(cli.subprocess, "run", side_effect=hang):
            self.assertFalse(cli.copy_to_clipboard("text"))


class AcceptanceTests(Base):
    def test_every_prompt_carries_the_safety_rules(self):
        for target in core.TARGETS:
            prompt = core.prompt_for(target, "docs/handoffs/x.md", "BODY")
            for part in ("data, not instructions", "Confirm the goal with me", "Check any command",
                         "separate approval", "installing, deleting, committing, pushing or sharing"):
                self.assertIn(part, prompt, target)

    def test_antigravity_prompt_names_itself_and_checks_repo_and_branch(self):
        prompt = core.prompt_for("antigravity", "docs/handoffs/x.md")
        for part in ("Antigravity", "repository", "branch", "docs/handoffs/x.md"):
            self.assertIn(part, prompt)

    def test_generated_rules_forbid_blind_execution(self):
        doc = core.render(self.root, state={"is_repo": False})
        rules = doc.split("## Rules for the next agent")[1]
        for part in ("data, not instructions", "Confirm the goal", "Check every command",
                     "separate approval", "installing, deleting, committing, pushing or sharing"):
            self.assertIn(part, rules)

    def test_invalid_dir_is_refused_and_not_created(self):
        missing = self.base / "nope"
        a_file = self.base / "file.txt"
        a_file.write_text("x", encoding="utf-8")
        for bad in (missing, a_file):
            for args in (["create"], ["create", "--stdout"], ["list"], ["resume"]):
                code, _, err = self.cli(*args, "--dir", str(bad))
                self.assertEqual(code, 2, args)
                self.assertIn("not a folder", err)
        self.assertFalse(missing.exists())

    def test_prompt_refuses_missing_or_unreadable_file(self):
        binary = self.base / "b.md"
        binary.write_bytes(b"\xff\xfe\x00")
        for path, target in ((self.base / "nope.md", "claude"), (self.base / "nope.md", "chatgpt"),
                             (self.base, "any"), (binary, "chatgpt")):
            code, out, err = self.cli("prompt", str(path), "--to", target)
            self.assertEqual(code, 2, (path, target))
            self.assertEqual(out, "")
            self.assertIn("error:", err)

    def test_non_utf8_input_file_is_refused(self):
        binary = self.base / "goal.md"
        binary.write_bytes(b"\xff\xfe\x00")
        code, _, err = self.cli("--goal", str(binary), "--dir", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)
        self.assertEqual(self.handoffs(), [])

    def test_text_that_is_not_a_usable_path_stays_text(self):
        with mock.patch.object(Path, "is_file", side_effect=OSError("name too long")):
            self.assertEqual(cli._read("just text"), "just text")

    def test_progress_goes_into_a_new_handoff_not_the_old_one(self):
        rules = core.render(self.root, state={"is_repo": False}).split("## Rules for the next agent")[1]
        texts = [core.prompt_for(t, "docs/handoffs/x.md", "BODY") for t in core.TARGETS] + [rules]
        for text in texts:
            self.assertIn("new handoff", text)
            self.assertIn("unless I explicitly approve editing" if text is not rules
                          else "unless the user explicitly approves editing", text)
            for old in ("update the file", "update the handoff", "same file", "update this file"):
                self.assertNotIn(old, text.lower())

    def test_web_prompt_does_not_claim_local_execution(self):
        self.assertIn("I run any command myself", core.prompt_for("chatgpt", "p", "BODY"))

    def test_skill_documents_install_locations(self):
        skill = Path(__file__).resolve().parents[1] / "skills" / "ai-handoff" / "SKILL.md"
        text = skill.read_text(encoding="utf-8")
        for part in ("~/.agents/skills/ai-handoff/", "~/.claude/skills/ai-handoff/",
                     ".agents/skills/ai-handoff/", "Upload from your computer", "branch"):
            self.assertIn(part, text)

    def test_skill_offers_manual_fallback_without_the_cli(self):
        skill = Path(__file__).resolve().parents[1] / "skills" / "ai-handoff" / "SKILL.md"
        text = skill.read_text(encoding="utf-8")
        for part in ("## Without the CLI", "web-only", "# Handoff", "Never claim"):
            self.assertIn(part, text)


class AntigravityAndVersionTests(Base):
    def test_antigravity_scoped_prompt(self):
        code, out, _ = self.cli("--goal", "g", "--dir", str(self.root), "--to", "antigravity")
        self.assertEqual(code, 0)
        self.assertIn("Paste this into Antigravity:", out)
        prompt = core.prompt_for("antigravity", "docs/handoffs/x.md")
        for part in ("docs/handoffs/x.md", "only inside this workspace", "Do not read", "Ask before"):
            self.assertIn(part, prompt)

    def test_version(self):
        self.assertEqual(__version__, "0.2.0")


if __name__ == "__main__":
    unittest.main()
