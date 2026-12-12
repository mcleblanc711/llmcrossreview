# The review loop

```
review prepare   free   writes the pinned request and its manifest
review run       PAID   checks, asks for approval, sends it to the reviewer once
merge-check      free   does an accepted APPROVE cover what you are about to merge?
```

Only a **Codex** reviewer can be run so far. The Claude adapter is a later phase.

## Run

```bash
llmcrossreview review run .llmcrossreview/requests/REVIEW_ITEM_c1_r1_claude-codex.request.md --dry-run
llmcrossreview review run .llmcrossreview/requests/REVIEW_ITEM_c1_r1_claude-codex.request.md
```

Run it **from your own terminal**. It writes under the git common directory and your home
directory, and a Codex builder sandbox can write neither.

Everything `run` knows about the request it reads from the manifest. It never searches the
Markdown and never regenerates it. Before asking for approval, all of this is checked, free:

- the request is not a draft; its bytes, size and end marker match the manifest;
- HEAD is the manifest's HEAD and the tree is clean, including untracked files;
- the contract and policy, reread at the pinned commits, have the pinned digests;
- the cycle, round and previous review match the accepted reviews, and the roles and
  contract match the cycle lock;
- the request is valid UTF-8 and at most 1,048,576 characters (Codex refuses more, and
  nothing is ever converted or truncated);
- the Codex CLI is a verified version, there is no project `.codex/config.toml`, and there is
  no global `AGENTS.md` (see below);
- the **sandbox preflight** passes (see below).

`--dry-run` stops here and prints what approval would cover. After approval, **everything is
checked again**, with a fresh sandbox profile. If anything approval covers has changed,
nothing is sent.

| Flag | Effect |
|---|---|
| `--dry-run` | every free check; nothing is sent |
| `--detach` | return as soon as the review is sent |
| `--model`, `--effort`, `--timeout` | override `[reviewer.codex]` and your Codex config |
| `--allow-global-instructions` | send although `$CODEX_HOME/AGENTS.md` reaches the reviewer; labelled |

The model and effort come from the flag, else `[reviewer.codex]` in the policy, else `model`
and `model_reasoning_effort` in your Codex config. A run with no model is refused. Nothing
else is read from your Codex config.

Exit status: 0 for an accepted review **whatever its verdict**, 1 if it was not accepted, 2
if it was refused before sending. To ask whether the change may merge, use `merge-check`.

## Approval

A paid review and a role reassignment need your approval. Either:

- run the command in your terminal: it shows what it will do and asks you to type `send` (or
  `reassign`) at `/dev/tty`; or
- if it was run without a terminal, it prints an action id. Run
  `llmcrossreview approve <id>` in your terminal, then run the command again; or
- for paid reviews, approve several sends ahead of time with a **standing grant**
  (`llmcrossreview grant create`, in your terminal). A send that matches its terms needs no
  prompt; see `docs/AUTOMATION.md`.

The id is a digest of the exact inputs: the clone, request and manifest digests, HEAD, cycle,
round, roles, contract, model, effort, timeout, CLI version, `readable_ignored`, any global
instructions and the labels. The text you are shown is made from those same inputs. An
`approve` grant is used **once**. It lives under `$XDG_STATE_HOME/llmcrossreview/approvals`.

This stops accidents by cooperating agents. It is not a security boundary: a process that
allocates its own terminal, or writes your state directory, can get past it.

## What the reviewer gets

The request is the reviewer's prompt, **byte for byte**, on standard input. A short, fixed
developer instruction is added (confined and read-only; first run `git rev-parse HEAD`; use
only the shell; write `Verdict:` only on line 2). It is recorded in the receipt.

Everything else the Codex CLI would add by default is turned off: repository `AGENTS.md`, the
skills list, subagents, hooks, plugins, apps, web search, goals, images, and the two blocks
that would **list every denied file by name** in the model's input. `docs/HOST-FACTS.md` and
`probes/codex_exec.py` record what was observed.

**Global instructions.** `$CODEX_HOME/AGENTS.md` and `AGENTS.override.md` reach the model
whatever the settings. `run` refuses while either has content, unless you pass
`--allow-global-instructions`, which binds their digests into the approval and labels the
review `GLOBAL-INSTRUCTIONS`.

### The sandbox

The reviewer's commands run in a Codex permission profile:

| Can read | Can't read |
|---|---|
| every tracked file | **every other untracked or ignored path**, unless listed in `readable_ignored` |
| the git directory: history, other branches, `.git/config` | built-in secret names (`.env`, `*.env`, `.ssh`, `.aws`, `.netrc`, …), even inside readable directories |
| system programs and libraries, the Codex install | this tool's records and artifacts (earlier reviews) |
| paths in `readable_ignored` | tracked files marked `skip-worktree` or `assume-unchanged` |
| | everything else outside the repository, including other worktrees |

It can change nothing on the host (it has a private `/tmp` that is thrown away) and its
commands have no network. Ignored files inside submodules are denied too.

`readable_ignored` is **project config, read at the policy ref**, so a branch under review
can't widen it. It is shown at approval and bound into it. Under a labelled
`--policy-from head` or `BOOTSTRAP` policy it comes from the branch; the label and the list
are both in the approval text.

**Preflight.** Before approval and again before sending, the profile is tried in
`codex sandbox`, which calls no model: every denied path, fresh canaries (ignored, in the
records, outside the repository), writes, and a local network connection must all be refused,
while `git rev-parse HEAD` and a tracked read must work. Otherwise nothing is sent.

## What counts as a review

All of these, or it is not accepted:

- line 1 is exactly `Reviewed commit: <HEAD>`, line 2 exactly `Verdict: APPROVE`,
  `CHANGES REQUESTED` or `INSUFFICIENT EVIDENCE`, line 3 exactly
  `Request end marker: <nonce>`;
- no other verdict anywhere, including quotes and code fences, and no second
  `Reviewed commit:` line naming another commit;
- the CLI exited 0 within the timeout, with one completed turn, no error event, and a
  non-empty reply that is the reviewer's last message;
- only messages, reasoning, shell commands and the plan list appear in the events. Any other
  item, including an MCP resource listing, or any unknown event, rejects the run;
- at least one successful command printed the request HEAD, so the sandbox worked and the
  reviewer looked at this revision from inside it;
- the bytes sent are the pinned request, and the reported input tokens are at least an eighth
  of its size in bytes;
- HEAD, the tree, the request and the manifest are unchanged when it finishes.

**Accepting proves a review ran, not that it was good.** Read it.

On delivery: that the CLI puts the whole prompt into the model's input is a host fact, tested
at 313 KB and at the size limit. The per-run token floor is a weak backstop, because the
count is summed over every model call. What a real model server does with a very long
conversation (for example compacting it) has not been observed.

| Outcome | Meaning |
|---|---|
| `accepted` | in the ledger, with its verdict |
| `rejected` | the run completed but breaks a rule above |
| `failed` | the CLI or the turn failed, or there was no reply |
| `timeout` | the reviewer was stopped |
| `stale` | what was reviewed changed during the run |
| `refused-by-provider` | the provider declined (for example "cybersecurity risk") |
| `lost` | the worker died; never a pass |

Nothing is retried automatically. Sending the same request again needs a new approval.

## Rounds, cycles and locks

The next round and its baseline come from the **accepted reviews**, never from a flag.
`author init` reads them, and `prepare` refuses an author file for another round.

- After `APPROVE` or `CHANGES REQUESTED`, the next request is the following round, measured
  from the commit that was reviewed. That commit must still be an ancestor of HEAD, so don't
  rebase or amend between rounds.
- `INSUFFICIENT EVIDENCE` is recorded, but decides nothing: the same round repeats against
  the same baseline.
- Anything not accepted changes nothing.

Roles and the contract digest **lock when the first paid review of a cycle is sent**,
whatever happens to it. `llmcrossreview review reassign ITEM --builder X --reviewer Y`
(approval) replaces the lock if nothing was accepted in the cycle; otherwise it starts the
next cycle at a broad round 1.

`llmcrossreview review status ITEM` shows the next round, the lock, accepted reviews and jobs.

## Jobs and records

The reviewer runs under a detached worker, so it outlives the shell that started it. Ctrl-C
while `run` waits stops the waiting, not the review. `llmcrossreview jobs list`,
`jobs status <id>` and `jobs wait <id>`. One lock per item stops a second send while one runs.

Records are under `<git-common-dir>/llmcrossreview/items/<item>/`:

- `attempts/<id>/`: the request and manifest as sent, the sandbox rules, every event, stderr,
  the reply, a receipt and the status. **Every attempt is kept.**
- `accepted/NNNN.json`: the ledger. Appending here is the only thing that makes a review count.
- `cycle/NNNN.json`: the history of locks.

Files are created exclusively and never rewritten (except a job's status). Records survive
removing a worktree and are **local to the clone**: they are not pushed, and a fresh clone
starts at round 1. An accepted reply is also copied to
`.llmcrossreview/reviews/<request name>.response.md` for the builder to read. That copy is
never overwritten and nothing relies on it.

## merge-check

`llmcrossreview merge-check ITEM` reads only the records. It exits 0 only if the latest
accepted review in the current cycle is `APPROVE`, under the locked roles and contract, of
the current HEAD, and the recorded files still match their digests. It fails for:

- `SAME-MODEL`, a draft, or a `NOT VERIFIED` request (gates not run; `gates_none = true`
  is a declared choice and passes);
- a dirty tree;
- a stale HEAD. HEAD may be past the approved commit only if that commit is its ancestor and
  the **net** difference touches nothing but `merge.post_approval_paths` and the item's
  status cell in the CSV backlog. Both come from the policy the approved review pinned.

Labels such as `BOOTSTRAP` or `GLOBAL-INSTRUCTIONS` are printed but don't fail it.

## Limits

- Tracked files, git history and `.git/config` are readable. A secret committed once, or a
  token written into a remote URL, can be read.
- The profile is a snapshot. A file created while the review runs is not denied by name.
- File **names** are not secret: a reviewer that lists a directory sees them. Only contents
  are refused.
- A repository with more than roughly 900 individually ignored paths can't be sandboxed: the
  deny list would not fit. `run` says which directories hold most of them. A wholly ignored
  directory is a single rule.
- A tracked file with a secret-like name (say `.env.example`) is denied on disk too. Inside
  the sandbox `git status` shows it as modified and a diff against the working tree fails.
  Its committed content stays readable through git history.
- The reviewer can't write in the repository, so tests that need to will not run. Tools that
  live outside the repository and the system directories (for example an interpreter under
  your home directory that a virtual environment links to) are not readable.
- A reply that mentions an earlier verdict in the form `Verdict: …` is rejected, even in
  prose about a previous round. The developer instruction asks the reviewer not to.
- `merge-check` compares trees. Commits after approval that cancel each other out are not
  seen, and it does not check whether the target branch has moved.
- Verified only on Linux with Codex 0.169.1, 0.174.0 and 0.177.3. Other versions are refused until the host probes
  pass with them.
