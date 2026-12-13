---
name: milestone-review
description: Use in a repository with a committed .llmcrossreview.toml when the user asks to build the next milestone or item, to send a finished milestone for review, to act on a review verdict, or to "keep going" through the backlog or briefs. Drives the llmcrossreview loop (gates, author file, prepare, paid review under a standing grant, fix rounds, merge-check, next item). Not for reviewing code yourself and not for other review tools.
---

# Milestone review loop (llmcrossreview)

You are the **builder** (Claude Code or Codex). Another model reviews. Your job is to carry each
item from brief to an accepted APPROVE with as few stops as possible, and to tell the user
(often on their phone) exactly what you need at each stop.

## Never

- Run `llmcrossreview approve`, `grant create`, `trust approve` or `review reassign`. They need
  the user's terminal; if one is needed, stop and say so.
- Pass `--no-verify`, `--draft` to a request you mean to send, `--allow-same-model`,
  `--allow-global-instructions`, `--model`, `--effort` or `--timeout` unless the user said to in
  this session. A standing grant only covers the terms it was granted with.
- Pass `--confirmed-round N` unless the user's own message in this session confirmed round N
  (see Round limits). Never carry a confirmation over from an earlier session or a summary.
- Edit the request or manifest files, the records, or `.llmcrossreview.toml` (that includes
  `llmcrossreview roles set`), or run `codex` or `claude` as a reviewer yourself.
- Push, open a PR or merge without the user's say-so in this session.
- Answer an approval prompt, or ask for a terminal (tty) for an `llmcrossreview` command.

## Running the commands

- Run each `llmcrossreview` command on its own, from the repository root: not after `cd … &&`,
  not in a pipe or `sh -c`, and without a terminal.
- **Codex:** every step works inside your sandbox except `review run`, which leaves it only
  through the user's allow rule for exactly `llmcrossreview review run`. If it fails with
  "the system refused this", stop and ask the user to run `llmcrossreview roles --check` in
  their terminal; don't ask for escalation to get round it. Git commands that write `.git`
  (`switch`, `add`, `commit`) need the user's rules or OK as usual.
- `jobs wait` can take as long as the review (up to 30 minutes). If your shell returns before
  it finishes, run it again.

## The loop

1. **Pick the item.** `llmcrossreview next` (or the item the user named). `llmcrossreview items`
   shows every item and its state. Read the brief or backlog row and work on a branch.
   `llmcrossreview roles show <ID>` shows who reviews it and with which model; if it reports
   `LOCKED` or `NOT SET`, stop and tell the user.
2. **Build** until the acceptance criteria are met. Commit. The tree must be clean.
3. **Gates.** `llmcrossreview gates run`. Fix and re-run until it passes.
4. **Author file.** `llmcrossreview author init <ID>`, then fill every section honestly:
   deliberate choices, the riskiest claims (as statements the reviewer can falsify), and from
   round 2, how each prior finding was dispositioned (fixed in which commit, or why not).
   `llmcrossreview author check <file>` must pass.
5. **Prepare.** `llmcrossreview review prepare <ID> --author <file>` (add `--base <parent>` for a
   stacked branch, and `--policy-from head` only if the user set the project up that way).
6. **Dry run.** `llmcrossreview review run <request> --dry-run`. Fix anything it refuses. Read
   its `round limits:` lines: a round past the check-in point or the cap is a stop (below).
7. **Send.** `llmcrossreview review run <request> --detach`.
   - "approved (standing grant …)": continue.
   - "no controlling terminal": no grant covers it. **Stop and notify** (below) with the
     `llmcrossreview approve <id>` command it printed and the "No standing grant covers it"
     reasons. Do not try to work around it.
8. **Wait.** `llmcrossreview jobs wait <job>`. Then read the reply file it names.
   - Not accepted (rejected, failed, timeout, refused): stop and notify; don't resend blindly.
9. **Act on the verdict.**
   - `CHANGES REQUESTED`: for each finding, reproduce it first (a failing test or a command
     whose output shows it), then fix. Commit, then go to step 3 for the next round. If the
     next round is past a round limit, have the fix committed and gates green before you stop,
     so the user's reply needs only the send.
   - `INSUFFICIENT EVIDENCE`: supply what the reviewer could not verify (tests, commands,
     clearer author text) and send the **same round** again from step 3.
   - `APPROVE`: run `llmcrossreview merge-check <ID>`. Notify. Unless the user already said how
     to land it (e.g. "stack the next one on this branch"), ask before pushing or merging.
10. **Next.** When the item is landed, or the user said to stack, go back to step 1.

Stop and notify also when the next round is past a round limit (below), when a gate keeps
failing for a reason outside the item, or when the brief is ambiguous.

## Round limits

The standing grant sets two numbers per cycle (`llmcrossreview grant list` shows them as
`rounds <check-in>/<cap>`; grants from before round limits read `3/5`):

- **Up to the check-in point**: send without asking.
- **Past the check-in point, up to the cap**: stop and ask once. A "continue" (or equivalent)
  confirms every round up to the cap and no further. Send each of those rounds with
  `--confirmed-round <its round>`.
- **Past the cap**: stop before **every** round and ask for that round by number. A reply covers
  only the round it names (or, if it names none, the one you asked about). "Continue" past the
  cap never means "unlimited".

The tool refuses a send past a limit without `--confirmed-round`, and the refusal names the
limit. That refusal is a stop, not something to work around. If you are unsure whether the
user confirmed a round, ask again.

## Notify

At every stop, and after each verdict, send the user a push notification if the
`PushNotification` tool is available, then write the same in the session (Codex: as your
message, which ends the turn). Keep it to what they
need on a phone:

```
<ID> round <N>: <verdict or what stopped>
Need: <the one action, e.g. "in a terminal: llmcrossreview approve 3f2a…" or "OK to merge?">
```

At a round limit:

```
<ID> round <N>: CHANGES REQUESTED; round <N+1> is past the <check-in 3 | cap 5>
Need: "continue" to send round <N+1>
```
