---
name: milestone-review
description: Use in a repository with a committed .llmcrossreview.toml when the user asks to build the next milestone or item, to send a finished milestone for review, to act on a review verdict, or to "keep going" through the backlog or briefs. Drives the llmcrossreview loop (gates, author file, prepare, paid review under a standing grant, fix rounds, merge-check, next item). Not for reviewing code yourself and not for other review tools.
---

# Milestone review loop (llmcrossreview)

You are the **builder**. Another model reviews. Your job is to carry each item from brief to an
accepted APPROVE with as few stops as possible, and to tell the user (often on their phone)
exactly what you need at each stop.

## Never

- Run `llmcrossreview approve`, `grant create`, `trust approve` or `review reassign`. They need
  the user's terminal; if one is needed, stop and say so.
- Pass `--no-verify`, `--draft` to a request you mean to send, `--allow-same-model`,
  `--allow-global-instructions`, `--model`, `--effort` or `--timeout` unless the user said to in
  this session. A standing grant only covers the terms it was granted with.
- Edit the request or manifest files, the records, or `.llmcrossreview.toml`, or call `codex`
  yourself.
- Push, open a PR or merge without the user's say-so in this session.

## The loop

1. **Pick the item.** `llmcrossreview next` (or the item the user named). `llmcrossreview items`
   shows every item and its state. Read the brief or backlog row and work on a branch.
2. **Build** until the acceptance criteria are met. Commit. The tree must be clean.
3. **Gates.** `llmcrossreview gates run`. Fix and re-run until it passes.
4. **Author file.** `llmcrossreview author init <ID>`, then fill every section honestly:
   deliberate choices, the riskiest claims (as statements the reviewer can falsify), and from
   round 2, how each prior finding was dispositioned (fixed in which commit, or why not).
   `llmcrossreview author check <file>` must pass.
5. **Prepare.** `llmcrossreview review prepare <ID> --author <file>` (add `--base <parent>` for a
   stacked branch, and `--policy-from head` only if the user set the project up that way).
6. **Dry run.** `llmcrossreview review run <request> --dry-run`. Fix anything it refuses.
7. **Send.** `llmcrossreview review run <request> --detach`.
   - "approved (standing grant …)": continue.
   - "no controlling terminal": no grant covers it. **Stop and notify** (below) with the
     `llmcrossreview approve <id>` command it printed and the "No standing grant covers it"
     reasons. Do not try to work around it.
8. **Wait.** `llmcrossreview jobs wait <job>`. Then read the reply file it names.
   - Not accepted (rejected, failed, timeout, refused): stop and notify; don't resend blindly.
9. **Act on the verdict.**
   - `CHANGES REQUESTED`: for each finding, reproduce it first (a failing test or a command
     whose output shows it), then fix. Commit, then go to step 3 for the next round.
   - `INSUFFICIENT EVIDENCE`: supply what the reviewer could not verify (tests, commands,
     clearer author text) and send the **same round** again from step 3.
   - `APPROVE`: run `llmcrossreview merge-check <ID>`. Notify. Unless the user already said how
     to land it (e.g. "stack the next one on this branch"), ask before pushing or merging.
10. **Next.** When the item is landed, or the user said to stack, go back to step 1.

Stop and notify also when round 3 of a cycle ends in `CHANGES REQUESTED`, when a gate keeps
failing for a reason outside the item, or when the brief is ambiguous.

## Notify

At every stop, and after each verdict, send the user a push notification if the
`PushNotification` tool is available, then write the same in the session. Keep it to what they
need on a phone:

```
<ID> round <N>: <verdict or what stopped>
Need: <the one action, e.g. "in a terminal: llmcrossreview approve 3f2a…" or "OK to merge?">
```
