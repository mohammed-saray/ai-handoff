"""ai-handoff command-line interface."""
from __future__ import annotations

import argparse
import contextlib
import errno
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

from . import __version__
from .core import (HANDOFF_MAX_BYTES, TARGETS, handoff_dir, is_within, next_steps_of, prompt_for,
                   recent_requests, render, scan_handoffs, slug)

# os.link failures that mean "this filesystem can't hard link". Anything else is a real write error.
_NO_LINK_ERRNOS = {None, errno.EPERM, errno.EACCES, errno.ENOSYS, errno.EMLINK, errno.EOPNOTSUPP,
                   getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}
_NO_LINK_WINERRORS = {1, 50}  # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED
_HEADER_BYTES = len(b"# Handoff")
_OUTSIDE = "docs/handoffs points outside the project; use --out to choose a path explicitly"


def _create_exclusive(path: Path, text: str) -> None:
    """Create path as UTF-8/LF, raising FileExistsError instead of ever overwriting.

    A reader never sees a partial handoff: the file is hard-linked into place when complete, or, without
    hard links, its "# Handoff" header is written last so resume/list skip it until then.
    """
    data = text.encode("utf-8")
    tmp = path.with_name(f".handoff-{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "xb") as fh:
            fh.write(data)
        try:
            os.link(tmp, path)  # atomic, and fails when the name is taken
            return
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in _NO_LINK_ERRNOS and getattr(exc, "winerror", None) not in _NO_LINK_WINERRORS:
                raise
        fh = open(path, "xb")
        try:
            with fh:
                fh.write(bytes(len(data[:_HEADER_BYTES])) + data[_HEADER_BYTES:])
                fh.flush()
                os.fsync(fh.fileno())
                fh.seek(0)
                fh.write(data[:_HEADER_BYTES])
        except BaseException:
            with contextlib.suppress(OSError):
                path.unlink()  # we created it just now
            raise
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _create_unique(folder: Path, stem: str, text: str) -> Path:
    n = 1
    while True:
        path = folder / (f"{stem}.md" if n == 1 else f"{stem}-{n}.md")
        try:
            _create_exclusive(path, text)
            return path
        except FileExistsError:
            n += 1


def copy_to_clipboard(text: str) -> bool:
    for cmd in (["clip"], ["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode("utf-16le" if cmd[0] == "clip" else "utf-8"), check=True,
                               timeout=10)
                return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False


def _read(value):
    """The text itself, stdin for '-', or the contents of the file it names. ValueError if unreadable."""
    try:
        if value == "-":
            return sys.stdin.read()
        p = Path(value) if value and len(value) < 260 else None
        try:
            is_file = bool(p) and p.is_file()
        except (OSError, ValueError):
            is_file = False  # not a usable path, so it is plain text
        return p.read_text(encoding="utf-8") if is_file else value or ""
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read {'stdin' if value == '-' else value} as UTF-8 text") from exc


def _refuse(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ai-handoff", allow_abbrev=False, description="Write a handoff file so another AI "
                                 "(Claude, Codex, Gemini, ChatGPT) can continue your task when you hit a limit.")
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("create", allow_abbrev=False, help="write a handoff file (default)")
    c.add_argument("--goal", "-g", default="", help="what the task is (text or a file path)")
    c.add_argument("--done", "-d", default="", help="what is finished")
    c.add_argument("--next", "-n", dest="next_steps", default="", help="what to do next")
    c.add_argument("--blockers", "-b", default="")
    c.add_argument("--notes", default="", help="free notes; '-' reads stdin")
    c.add_argument("--to", choices=sorted(TARGETS), default="any", help="who continues (tailors the prompt)")
    c.add_argument("--dir", default=".", help="project root (default: .)")
    c.add_argument("--out", help="output path, must not exist (default: docs/handoffs/<date>-<goal>.md)")
    c.add_argument("--include-logs", action="store_true",
                   help="opt in: add your recent requests from Claude/Codex logs for this project (redacted)")
    c.add_argument("--no-logs", action="store_true", help="never read logs (the default; wins over --include-logs)")
    c.add_argument("--stdout", action="store_true", help="print the handoff instead of writing a file")
    c.add_argument("--copy", action="store_true", help="copy the ready-to-paste prompt to the clipboard")
    p = sub.add_parser("prompt", allow_abbrev=False, help="print the paste-ready prompt for an existing handoff")
    p.add_argument("file")
    p.add_argument("--to", choices=sorted(TARGETS), default="any")
    ls = sub.add_parser("list", allow_abbrev=False, help="list handoffs in docs/handoffs")
    ls.add_argument("--dir", default=".")
    r = sub.add_parser("resume", allow_abbrev=False, help="show the newest handoff and its next steps")
    r.add_argument("--dir", default=".")
    ap.add_argument("--version", action="version", version=f"ai-handoff {__version__}")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version"):
        argv.insert(0, "create")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    if a.cmd == "prompt":
        path = Path(a.file)
        try:
            if not path.is_file():
                return _refuse(f"{path} is not a file")
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            return _refuse(f"cannot read {path} as UTF-8 text")
        print(prompt_for(a.to, str(path).replace("\\", "/"), content if a.to == "chatgpt" else ""))
        return 0
    try:
        is_dir = Path(a.dir).is_dir()
    except (OSError, ValueError):
        is_dir = False
    if not is_dir:
        return _refuse(f"--dir {a.dir} is not a folder")

    if a.cmd in ("list", "resume"):
        root = Path(a.dir).resolve()
        files = scan_handoffs(root)
        if not files:
            print("no handoffs yet — run `ai-handoff --goal \"...\"`")
            return 0 if a.cmd == "list" else 1
        if a.cmd == "list":
            for path, mtime_ns, _ in files:
                shown = (Path(a.dir) / path.relative_to(root)).as_posix()
                print(f"{datetime.fromtimestamp(mtime_ns / 1e9):%Y-%m-%d %H:%M}  {shown}")
        else:
            path, _, text = files[0]
            print(f"Latest handoff: {path.relative_to(root).as_posix()}\n")
            print(next_steps_of(text) or "(no 'Next steps' in this file)")
        return 0

    root = Path(a.dir).resolve()
    out = Path(a.out) if a.out else None
    if out and not a.stdout and os.path.lexists(out):
        return _refuse(f"{out} already exists; choose another --out path")
    if not out and not a.stdout and not is_within(handoff_dir(root), root):
        return _refuse(_OUTSIDE)
    try:
        goal, done, next_steps, blockers, notes = (
            _read(v) for v in (a.goal, a.done, a.next_steps, a.blockers, a.notes))
    except ValueError as exc:
        return _refuse(str(exc))
    doc = render(root, goal=goal, done=done, next_steps=next_steps, blockers=blockers, notes=notes, target=a.to,
                 requests=recent_requests(root) if a.include_logs and not a.no_logs else None)
    if a.stdout:
        print(doc)
        return 0
    size = len(doc.encode("utf-8"))
    if size > HANDOFF_MAX_BYTES:
        limit = f"handoff is too large ({size} bytes, limit {HANDOFF_MAX_BYTES}) for resume and list"
        if not out:
            return _refuse(f"{limit}; shorten the input")
        print(f"warning: {limit}; they will skip it", file=sys.stderr)
    try:
        if out:
            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                _create_exclusive(out, doc)
            except FileExistsError:
                return _refuse(f"{out} already exists; choose another --out path")
        else:
            # Check again now: reading inputs and logs took time. Then pin the real folder and re-check it.
            folder = handoff_dir(root)
            if not is_within(folder, root):
                return _refuse(_OUTSIDE)
            folder.mkdir(parents=True, exist_ok=True)
            folder = folder.resolve()
            if not is_within(folder, root):
                return _refuse(_OUTSIDE)
            stem = f"{datetime.now():%Y-%m-%d-%H%M}-{slug(goal.splitlines()[0] if goal else root.name)}"
            out = _create_unique(folder, stem, doc)
    except OSError as exc:
        return _refuse(f"cannot write the handoff: {exc.strerror or exc}")
    try:
        shown = out.resolve().relative_to(root).as_posix()
    except ValueError:
        shown = out.as_posix()
    prompt = prompt_for(a.to, shown, doc)
    print(f"✓ handoff written: {shown}  (~{len(doc) // 4} tokens)\n")
    print(f"Paste this into {TARGETS[a.to]}:\n")
    print(prompt if a.to != "chatgpt" else prompt.split("\n---\n")[0] + "\n---\n…[full file content]")
    if a.copy:
        print("\n(copied to clipboard)" if copy_to_clipboard(prompt) else "\n(clipboard tool not found)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
