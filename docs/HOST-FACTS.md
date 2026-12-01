# Host facts (phase 0)

Observed behaviour that the design depends on. Re-run the probes after any CLI upgrade; a
result recorded for one version says nothing about another.

Platform: Linux, Python 3.14.4, git 2.53.0. Claude Code **2.1.333**. Codex CLI **0.169.1**.
All checks below were free: no real model was called. `uv run pytest -v` reruns every probe;
statements marked *manual* are one-off observations that no test repeats.

## Codex as reviewer

`python3 probes/codex_sandbox.py` — 15/15 passed.

| Check | Result |
|---|---|
| Read tracked file, `git rev-parse`, `git diff`, allowlisted ignored directory | allowed |
| `.env`, ignored file beside a tracked one, ignored file by path, file in ignored directory | refused |
| Record mirror inside the (readable) git directory | refused |
| Files outside the repo, including a temp-directory sibling | refused |
| Network to a local listener | refused |
| New file, tracked-file append, write into `.git` | refused |

Each refusal has a control showing the same command succeeds outside the sandbox. With only
the "deny every untracked or ignored path" rule removed, the three ignored-file reads
succeeded: a deny list of secret **names** does not protect other ignored files.

**Repository instructions reach the model by default.** `python3 probes/codex_instructions.py`
uses `codex debug prompt-input` with a temporary `CODEX_HOME`: a
repo `AGENTS.md` appeared in the model input; with `-c project_doc_max_bytes=0` it did not.
`$CODEX_HOME/AGENTS.md` appeared **in both cases**. So the adapter must set
`project_doc_max_bytes=0` and separately detect a global `AGENTS.md`.
Limit: measured with `debug prompt-input`, not with an `exec` run.

## Claude as reviewer

`python3 probes/claude_confinement.py`. The CLI talked to a fake model server on loopback,
with a temporary HOME and config directory and a dummy key. The fake model attempted each
escape, so refusals were observed. A control with `--add-dir` could read the outside file.

| Attempt | Result |
|---|---|
| Outside read: absolute, `..`, file symlink, directory symlink | refused |
| Outside Grep and Glob; Grep following in-tree symlinks | refused / no match |
| Write (inside and outside), Bash, WebFetch | "No such tool available" |
| Repo `CLAUDE.md`, `AGENTS.md`, settings hook, `.mcp.json` | not loaded or run |
| Planted user-level `CLAUDE.md`, hooks, allow rules, extra directories | not loaded or applied |

Facts for the acceptance check:

- The `system/init` event lists `tools` (`Glob`, `Grep`, `Read`) and an empty `mcp_servers`.
- The API request also carries `DeferredToolPlaceholder`, a built-in stub labelled "never
  call this tool". It is not in the init list.
- A successful Read has `tool_use_result.file.{startLine,numLines,totalLines}` on its `user`
  event, so coverage of the request through its last line is checkable.
- Refused reads appear in `result.permission_denials`. Calls to **unavailable** tools do not:
  they are only error tool results. Acceptance must therefore inspect every `tool_use` name.
- The captured model input had no home paths, memory files or git status.

Not shown: behaviour with a real login (OAuth, managed settings), a real model's event
stream, or very large requests. One real run is still needed before relying on this adapter.

## Terminal approval

| From | Open `/dev/tty` | Allocate its own pty |
|---|---|---|
| Claude Code's shell tool (*manual*) | no controlling terminal, so refused | **possible** |
| Codex `:workspace` sandbox, launched **with** a controlling terminal | refused | **possible** |

The Codex row is tested with a control: outside the sandbox, under the same pseudo-terminal,
opening `/dev/tty` succeeds. (A run from a shell with no terminal would "refuse" either way
and show nothing.)

A `/dev/tty` confirmation stops an agent from approving by accident. It does not stop a
process that deliberately creates a terminal. It is not a security boundary.

## Claude Code `PreToolUse` hook

`python3 probes/claude_hook_ask.py`. In `manual`, `acceptEdits`, `dontAsk` and `auto`, a
matching allow rule let the command run; adding a hook that answers `ask` blocked it (no one
could answer in this headless test). Bypass mode and interactive sessions were not tested.

## Codex as builder

`python3 probes/codex_builder_limits.py`, built-in `:workspace` profile.

| Action | Result |
|---|---|
| Write inside the worktree | allowed |
| Write in the system temp directory (`/tmp`) | allowed |
| Write `.git`, or outside the worktree | refused |
| Network | refused |

Consequences: `prepare`, gates and job state must write only inside the worktree. The cycle
lock and record mirror (in the git common directory) are written only by `run`, which a human
starts from their own terminal. A project that needs network for its gates will need an
escalation or a terminal.

## Jobs

*Manual.* A child started with `start_new_session=True` and detached stdio finished after the command
that launched it had returned.

## Still open

- MCP approval and tool-timeout behaviour, and job survival across an MCP host restart
  (needs the server; phase 3).
- One real Claude reviewer run with a logged-in CLI (paid; phase 2b).
