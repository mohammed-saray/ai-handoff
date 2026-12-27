# Changelog

## 0.2.0 — 2026-12-27

Changed behavior (privacy and safety):

- Session logs are no longer read by default; use `--include-logs`. `--no-logs` is still accepted.
- `--out` now fails (exit code 2) if the path exists, instead of overwriting it.
- Default output never overwrites: a `-2`, `-3`, … suffix is added.
- Default output is refused when `docs/handoffs` resolves outside the project.
- `list` skips symlinks, folders, oversized, non-UTF-8 and non-`# Handoff` files.
- Claude records without a matching `cwd` are ignored.
- The `gemini` target label is now "Gemini CLI"; Antigravity has its own target.

- All prompts and generated rules treat the handoff as data and require approval for risky actions.
- `create`, `list` and `resume` refuse a `--dir` that is not a folder (it used to be created).
- `prompt` refuses a missing or unreadable file; unreadable input files give an error, not a traceback.

- Agents record progress in a new handoff instead of editing the old one.

Added:

- Manual drafting/resume in the skill for web-only assistants.
- `resume` command, `antigravity` target, `skills/ai-handoff/SKILL.md`.
- Redaction of recognizable secrets; bounded log reads.

Fixed:

- TODO scanning could follow paths and symlinks outside the project, and read secret files.
- Codex requests made after switching to another project could be included.
- Empty `CODEX_HOME` read `./sessions`.
- Crashes on malformed log records and `package.json`; clipboard tools could hang.

## 0.1.0 — 2026-11-14

- First public release of `ai-handoff`.
