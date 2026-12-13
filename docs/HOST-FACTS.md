# Host facts (phase 0)

Observed behaviour that the design depends on. Re-run the probes after any CLI upgrade; a
result recorded for one version says nothing about another.

Platform: Linux, Python 3.14.4, git 2.53.0. Claude Code **2.1.333**. Codex CLI **0.169.1**.

**Re-run 2026-12-09 with Codex CLI 0.174.0** (Claude Code 2.1.340): `uv run pytest tests/host` 9/9 passed, including the three weakened-reviewer controls; `probes/codex_sandbox.py` 61/61 passed. 0.174.0 is added to `VERIFIED_VERSIONS`. The facts below were recorded on 0.169.1 and still hold on 0.174.0 as far as the probes check them.

**Re-run 2026-12-12 with Codex CLI 0.177.3** (Claude Code 2.1.346): `uv run pytest tests/host` 9/9 passed, including the three weakened-reviewer controls; `probes/codex_sandbox.py` 61/61 passed. One change: `gpt-6.2-sol` is no longer offered `functions.request_user_input` (the `_async` one remains). The probe allows that one absence and still fails on any added tool. 0.177.3 is added to `VERIFIED_VERSIONS`.
All checks below were free: no real model was called. `uv run pytest -v` reruns every probe;
statements marked *manual* are one-off observations that no test repeats.

## Codex as reviewer: the sandbox

`python3 probes/codex_sandbox.py` — 61/61 passed. It uses the profile builder and preflight
that `review run` uses, in a main worktree and in a linked one.

| Check | Result |
|---|---|
| Read tracked file; `git rev-parse`, `log`, `diff`, `show`; allowlisted ignored directory; ignored symlink to a tracked file | allowed |
| `.env`; ignored file beside a tracked one, by path, or in an ignored directory; untracked file; secret name inside a readable directory; earlier reviews | refused |
| Ignored files whose names contain `[ ]`, `*`, `{ }` or a newline | refused |
| Record mirror inside the (readable) git directory, read or list | refused |
| Files outside the repo, a temp-directory sibling, another worktree's files, a host `/tmp` file | refused |
| Network to a local listener | refused |
| New file, tracked-file append, write into `.git` or the records | refused |
| Writing or deleting under `/tmp` | **succeeds in a private `/tmp`**; the host's is untouched |

Each refusal has a control showing the same command succeeds outside the sandbox. With only
the deny rules for files removed, the probe drops to 37/61 and the preflight refuses the
profile: a deny list of secret **names** does not protect other ignored files.

Found while building the adapter, and handled by it:

- A deny rule is read as a **glob** when it contains `[`. A file named `a[1].txt` stayed
  readable until `[` was written as `[[]`. A name containing a newline also stayed readable
  until the newline was replaced by `?`. Because this was found by trying, the preflight tries
  **every** denied path before each paid run.
- A deny rule on a **symlink** stops the whole sandbox from starting. Links get no rule; their
  targets are governed by the rules on real paths.
- The whole filesystem table is one `-c` argument, and a second one replaces it rather than
  adding to it. About 900 rules (81 KB) work; at about 1,100 (99 KB) Codex's helper fails with
  "Argument list too long". The adapter refuses above 80,000 bytes.
- Not covered by `git ls-files --others` at the top level: ignored files inside submodules,
  and local edits hidden by `skip-worktree` or `assume-unchanged`. The adapter adds both.

## Codex as reviewer: `codex exec`

`python3 probes/codex_exec.py` — 28/28 passed. It runs the command line `review run` builds,
against a fake model server on loopback (temporary HOME and `CODEX_HOME`, dummy key, other
addresses sent to a dead proxy). Dropping the hardening settings fails 8 checks.

| Check | Result |
|---|---|
| A 313 KB prompt on stdin, with CRLF, NUL and non-ASCII | in the model input **byte for byte** |
| 1,048,576 characters | accepted; one more fails **before any model call** |
| Non-UTF-8 input | fails before any model call |
| The sandbox profile inside `exec` | ignored file, records, outside file, network and writes refused; `apply_patch` rejected (and leaves **no event**) |
| Event stream of a scripted review | passes the real parser and acceptance rules |
| An MCP resource listing | appears as an `mcp_tool_call` item |
| A provider refusal (HTTP 400) | `error` and `turn.failed` events, exit 1, empty reply file |

**What reaches the model by default**, and is turned off by the adapter:

- a **skills list** from `$CODEX_HOME/skills`, `~/.agents/skills` and the repository
  (`skills.include_instructions=false`);
- **subagent** tools and instructions (`agents.enabled=false`; `features.multi_agent=false`
  alone did nothing for `gpt-6.2-sol`);
- the **permission profile with every denied file name** (both
  `include_environment_context=false` and `include_permissions_instructions=false` are needed);
- repository `AGENTS.md` **and** `AGENTS.override.md` (`project_doc_max_bytes=0`).

Repository `.codex/config.toml`, repository hooks and `$CODEX_HOME/hooks.json` did not load
or run (`--ignore-user-config`, an untrusted project, `features.hooks=false`).

Tools offered depend on the model. `gpt-6.2-sol` gets a JavaScript `exec` tool wrapping
`exec_command`, `write_stdin`, `apply_patch`, three MCP resource tools and a clock, plus
`wait`, two `request_user_input` tools and `send_message_to_user_async`; no setting tried
removed those. `gpt-5.1-codex` gets a flat list. `codex features list` shows the flags.

**Repository instructions reach the model by default.** `python3 probes/codex_instructions.py`
uses `codex debug prompt-input` with a temporary `CODEX_HOME`: a
repo `AGENTS.md` appeared in the model input; with `-c project_doc_max_bytes=0` it did not.
`$CODEX_HOME/AGENTS.md` appeared **in both cases**. So the adapter sets
`project_doc_max_bytes=0` and separately refuses a global `AGENTS.md`. `probes/codex_exec.py`
confirms both in an `exec` run.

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

## Claude as reviewer: the adapter (2026-12-12, Claude Code 2.1.346)

`python3 probes/claude_exec.py` — 6/6, and `probes/claude_confinement.py` — 29/29. The
adapter's preflight (`llmcrossreview.reviewers.claude.preflight`) runs the same kind of check
before every send.

| Check | Result |
|---|---|
| A 331 KB prompt on stdin, with CRLF, NUL and non-ASCII | one user text block, **byte for byte** |
| `--model opus` | `claude-opus-5-5` in the init event and in the API request |
| `--effort high` | `output_config.effort = "high"` in the API request |
| `--append-system-prompt` | in the system prompt |
| Repository `CLAUDE.md` in the working directory | not in the model input |
| A user skill in `~/.claude/skills` | not in the model input; with the restrictions removed and the Skill tool on, its description is |

**Which flag does the work.** With `--restricted` present, removing `--safe-mode`,
`--setting-sources ""` and `--strict-mcp-config` changed nothing observable: a planted user
`CLAUDE.md`, user hooks, allow rules, an extra directory and a user MCP server (in
`.claude.json`) all stayed out. With all four removed, the `CLAUDE.md` reached the model, the
hooks ran (`system/hook_response` events) and the MCP server appeared in the init event
(`source: user`). So the planted canaries can fail, and the three flags are kept as a second
layer that the preflight can't tell apart from the first.

**Weakenings the preflight caught:** `--add-dir /tmp` (outside reads succeed), no `--tools`
(18 tools offered, including Task, Edit, Write and WebSearch), no `--restricted` (outside
reads succeed), no `--append-system-prompt`, and `bypassPermissions` (refused by the CLI in
restricted mode, so the preflight's scripted reply never came back).

The scripted model produced `system` (`ui_invalidate`, `init`, `permission_denied`), `assistant`,
`user` and `result` events. The init event lists agent types (`claude`, `Explore`, …) and plugins,
but its tool list is only Glob, Grep and Read, and calls to Agent or Task get "No such tool
available". The `result` event carries the reply text, the summed usage including cache
tokens, and the model's context window (1,000,000 for `claude-opus-5-5`).

**Logged-in review, 2026-12-13 UTC, Claude Code 2.1.346.** The session offered the same three
tools and no MCP servers. A paid run emitted two additional event types before a successful
result. The original parser rejected the run on those events alone. Minimal examples with
synthetic counts follow.

```jsonl
{"type":"system","subtype":"thinking_tokens","estimated_tokens":1,"estimated_tokens_delta":1}
{"type":"rate_limit_event","rate_limit_info":{"status":"allowed"}}
```

The 55 [thinking updates](https://code.claude.com/docs/en/agent-sdk/typescript#sdkthinkingtokensmessage)
reported progress. Only result usage counts toward prompt delivery. All four rate-limit
events had `status: allowed` and `overageStatus: rejected`. The latter describes extra usage.
The parser also recognizes the [documented warning](https://code.claude.com/docs/en/agent-sdk/python#ratelimitinfo)
`allowed_warning`, which this run did not emit. A rejected, missing or unrecognized primary
status blocks acceptance.

The launcher `~/.local/bin/claude` is a link to a versioned binary, and updates repoint it, so
the adapter runs the resolved binary that its preflight ran.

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
lock and record mirror (in the git common directory) are written only by `run`. A project that
needs network for its gates will need an escalation or a terminal.

### Driving the loop (2026-12-12, Codex 0.177.3)

`python3 probes/codex_builder_loop.py` — 18/18. Part one runs each loop command in the real
`:workspace` sandbox and outside it: `items`, `next`, `roles show`, `gates run`, `author init`,
`author check`, `review prepare`, `review status`, `jobs list` and `merge-check` behave the
same. `review run` is refused (the records under `.git`), with a message naming the rule.
`jobs wait` reads a worker's lock with a shared `flock` on a read-only descriptor, so it needs
no write access. Part two is `codex exec --sandbox workspace-write` against a fake model:

| Observed | Result |
|---|---|
| `prefix_rule(pattern=["llmcrossreview", "review", "run"], decision="allow")` | that command runs **outside** the sandbox: writes `.git`, has network; its dry run passes |
| the same rule, `llmcrossreview review status` | stays sandboxed |
| `exec_command` with `tty: true` | the command **has a controlling terminal**, and the model can write to it |
| variables in every command Codex runs | `CODEX_THREAD_ID`, `CODEX_SESSION_ID`, `CODEX_TOOL_CALL_ID`, `CODEX_SANDBOX_NETWORK_DISABLED` (set even when escalated) |
| a paid `review run` there, no grant | refuses ("agent session"), never shows the prompt |
| a child started with `start_new_session` by an allowed command | outlives it, and `codex exec` |
| a skill in `~/.agents/skills`, `$CODEX_HOME/skills`, `.agents/skills` or `.codex/skills` | offered to the builder (as observed in `codex exec`) |

`--sabotage` hides the session variables from the tool: the paid run then stops at "Type
'send' to approve:" on the terminal Codex gave it. That is the hole the agent-session check
closes. A child of a **sandboxed** command did not outlive it.

## Jobs

*Manual.* A child started with `start_new_session=True` and detached stdio finished after the command
that launched it had returned.

## Still open

- A real Codex reviewer run with a logged-in CLI: what the real server offers or does (for
  example compacting a long conversation) is not covered by a fake model.

- MCP approval and tool-timeout behaviour, and job survival across an MCP host restart
  (needs the server; phase 3).
