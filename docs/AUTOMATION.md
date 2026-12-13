# Running the loop unattended

```
grant create   at your terminal   approve up to N paid reviews ahead of time, on fixed terms
grant list     free               what is granted, used and when it expires
grant revoke   free               take a grant back
items          free               every item of the spec and where its review stands
next           free               the first item that is not approved
```

## Standing grants

Every paid send needs approval. At your terminal, `review run` asks you; an agent's shell has
no terminal, so it stops with an action id. A **standing grant** approves several sends ahead
of time, so an agent can carry an item through its rounds, and on to the next item, while you
are away.

```bash
llmcrossreview grant create --item M03-orders --sends 3 --hours 12   # or --any-item
llmcrossreview grant create --any-item --permanent                   # no expiry, no send cap
llmcrossreview grant create --any-item --permanent --check-in-after 3 --max-rounds 5
```

Run it in the repository, in your own terminal: it shows the terms and asks you to type
`grant` at `/dev/tty`. The terms are what a send would use **now**:

| Fixed by the grant | May differ between sends |
|---|---|
| the clone, builder, reviewer, contract and its digest | the commit and the diff base |
| where the policy is read (`base`, `head`, `bootstrap`), the policy ref, and the exact config file bytes | the round and cycle |
| the resolved model, effort and timeout, and the Codex version | the request; the Claude Code version (proved by the preflight on each send) |
| `readable_ignored` and any global instruction files (with digests) | |

A send that matches all of them, for a listed item, before expiry, uses one of the `--sends`.
Anything else, including a changed `~/.codex/config.toml` model or `/model` default in Claude
Code, a `--model` flag, or a branch
that edits the config under `--policy-from head`, is not covered: the run stops and lists
which term differs. A grant never covers a same-model review or a request whose gates were not
run. Moving the policy ref (merging an earlier item into `main`) does not void a grant as long
as the config file is unchanged.

For a **Claude** reviewer, `grant create` runs the free preflight to resolve the model alias,
and the grant binds the resolved id: if `opus` comes to mean a newer model, the next send stops
and says so. The Claude Code version is not bound, because Claude Code updates itself often and
every send proves the installed version with its own preflight; the receipt records it.

Order of approval: a one-time `llmcrossreview approve <id>` for exactly this send, then a
standing grant, then the terminal prompt. The receipt records which, e.g.
`standing grant g1a2b3c4d5e6 (send 2 of 3)`.

Limits: at most 50 sends and 7 days per grant, unless it is **permanent**. A `--permanent`
grant never expires, and without `--sends` it has no cap on sends (`--sends N`, at most 50,
keeps a lifetime cap). Its terms bind exactly as above. So "permanent" means no clock, not "any
terms": a Codex upgrade, a changed model in `~/.codex/config.toml`, or an edit to
`.llmcrossreview.toml` stops the next send and names the term that differs. Then revoke it and
create a new one. `grant list` shows it as `permanent`, with uses counted as `n/∞`, and each
receipt reads `standing grant g… (send n of unlimited)`. Permanent grants are stored as record
schema 2; schema-1 grants load as before. Grants live under
`$XDG_STATE_HOME/llmcrossreview/grants`; each send claims a numbered use file with an exclusive
create, so concurrent sends can't exceed the count. As with all approval here, this stops
accidents by cooperating agents. It is not a security boundary.

## Round limits

A grant also bounds how many rounds of one cycle it carries on its own. You set two numbers when
you create it: `--check-in-after` (default 3) and `--max-rounds` (default 5, at most 20), with
`1 ≤ check-in ≤ max`. For a send of round R:

| Round | The grant covers it when |
|---|---|
| R ≤ check-in | always (the other terms permitting) |
| check-in < R ≤ max | `review run --confirmed-round R` is passed. The builder asks once at the check-in; one "continue" covers every round up to max |
| R > max | `--confirmed-round R`, after the builder asked you about **this** round |

Rounds count per cycle; a new cycle needs `review reassign`, which is a terminal approval. The
tool cannot see the chat: `--confirmed-round` is the builder's statement that you confirmed the
round, and it must equal the request's round. It turns going on into a deliberate, recorded
step instead of something the loop drifts into. Like the rest of approval here, it stops
accidents by cooperating agents; it is not a security boundary. A one-time `approve` at your
terminal still covers any single send whatever its round.

Without the flag, a send past a limit stops and names it:

```
No standing grant covers it:
  - grant g1a2b3c4d5e6: round 6 is past the cap of 5 rounds per cycle: ask the user in chat
    about this round; if they confirm, send again with --confirmed-round 6
```

`review run --dry-run` prints a `round limits:` line per grant, and the receipt records a
confirmed round, e.g. `standing grant g… (send 7 of unlimited; round 6 past cap 5, confirmed in
chat)`. `grant list` shows the limits as `rounds 3/5`. Grants are stored as record schema 3.
Grants made before round limits (schemas 1 and 2) load with the defaults 3 and 5. That narrows
what they cover, so it cannot spend more than before; recreate one to choose other limits.

## Which item next

`llmcrossreview items` lists the spec in order with each item's state: `not reviewed`,
`review running`, `CHANGES REQUESTED in round N`, `INSUFFICIENT EVIDENCE in round N`, or
`approved`. `llmcrossreview next` prints the first that is not approved (`--id-only` for just
the id; `--skip-status Done`, repeatable, skips CSV rows by status).

Briefs are ordered by file name, so name them to sort in build order: `M01-schema.md`,
`M02-ingest.md`, … Backlog rows keep their CSV order. The state comes from this clone's review
records, like `merge-check`.

## The loop skill

`integrations/claude/skills/milestone-review/SKILL.md` tells the builder, Claude or Codex, how to
run the loop: build, gates, author file, prepare, dry run, send under a grant, wait, reproduce and fix
findings, next round, `merge-check`, next item. It stops and sends a push notification when it
needs you: no grant covers a send, a reply was not accepted, the next round is past the
grant's check-in point or cap (it asks in chat; see Round limits), or an approved item needs
landing. It never approves, grants, pushes or merges.

Install it for your user (every repository), from your llmcrossreview checkout:

```bash
ln -s "$PWD/integrations/claude/skills/milestone-review" ~/.claude/skills/milestone-review  # Claude
mkdir -p ~/.agents/skills
ln -s "$PWD/integrations/claude/skills/milestone-review" ~/.agents/skills/milestone-review  # Codex
```

`llmcrossreview roles --check` says whether the project's builder is ready, and what is
missing. Neither reviewer sees the skill: the Codex reviewer loads no skills, and the Claude
reviewer's preflight plants one and checks that it stays out.

### A Codex builder

Codex runs commands in a sandbox that can write only the worktree and `/tmp`, with no network.
Every step of the loop works there except `review run`: it writes the records under `.git` and
the approval state under your home directory, and its reviewer needs the network. Allow that
one command out of the sandbox with a rule (the line `roles --check` prints):

```bash
echo 'prefix_rule(pattern=["llmcrossreview", "review", "run"], decision="allow")' \
  >> ~/.codex/rules/default.rules
```

The rule matches exactly `llmcrossreview review run …`; `approve`, `grant` and `trust` stay
sandboxed. A send still needs a standing grant whose terms match, as for Claude: the rule only
lets the command write its records.

**Nothing asks inside an agent session.** Codex gives a command a terminal if its model asks,
and the model can type into it. So when `CODEX_THREAD_ID` (or Claude Code's `CLAUDECODE`) is
set, `review run`, `approve`, `grant create` and `trust approve` never prompt: they refuse and
print the command to run in your own terminal. A Codex command can't approve its own send.

Committing needs Codex to write `.git` too: `git add`, `git commit` and `git switch` need your
rules or your OK, as in any Codex session. `probes/codex_builder_loop.py` shows all of this on
the installed Codex, without a real model.

## From a phone

With Claude building, through Claude Code's remote control:

1. At your desk, in the project: `claude --remote-control <name>`. The session shows up in the
   Claude app.
2. In a terminal there: `llmcrossreview grant create --any-item --sends 6 --hours 12`, or once
   and for good: `llmcrossreview grant create --any-item --permanent`.
3. From the phone: "build the next milestone and send it for review". Claude follows the skill
   and notifies you at each verdict or stop.
4. A stop that needs your terminal (a send outside the grant) shows the exact command. Run it
   over SSH from the phone, or create a wider grant when you are back.
