# LLMcrossreview

Bounded, commit-pinned cross-model code review. Either model builds and the other reviews:
Claude builds and Codex reviews, or Codex builds and Claude reviews.

**Status: phase 2b.** `prepare` writes a pinned review request for free. After your approval,
`review run` sends it to a confined Codex or Claude reviewer and validates the reply. `merge-check`
checks whether an accepted approval covers what you are about to merge.
`docs/HOST-FACTS.md` records what the two CLIs were observed to enforce. The scripts in
`probes/` reproduce those checks.

## Install

```bash
uv tool install git+https://github.com/mcleblanc711/llmcrossreview   # or: uv sync, then uv run
```

Python 3.11+, Linux, git. The core has no dependencies outside the standard library.

## Plan a change

Turn a design discussion into milestones and branch-sized tasks with testable acceptance
criteria. The template includes a builder handoff and instructions for exporting the agreed
tasks as a CSV backlog or Markdown briefs. [Planning guide](docs/PLANNING.md)

## Use

```bash
llmcrossreview init --preset python --spec csv --builder codex --reviewer claude   # commit it on main
echo ".llmcrossreview/" >> .gitignore               # artifacts must not dirty the tree
llmcrossreview trust show                           # what the gates will run
llmcrossreview trust approve                        # in your own terminal; confirms at /dev/tty
llmcrossreview gates run                            # inner loop; stops at the first failure
llmcrossreview author init ITEM                     # .llmcrossreview/author/ITEM_c1_r1.md
#   ...fill every section of the author file...
llmcrossreview review prepare ITEM --author .llmcrossreview/author/ITEM_c1_r1.md
llmcrossreview review run .llmcrossreview/requests/<name>.request.md --dry-run   # free
llmcrossreview review run .llmcrossreview/requests/<name>.request.md             # PAID; asks first
llmcrossreview merge-check ITEM
```

Run `review run` from your own terminal. How it decides what counts, what the reviewer can
read, and the limits: `docs/REVIEW.md`.

## Choose who reviews

```bash
llmcrossreview roles                                  # builder, reviewer, model, and where each comes from
llmcrossreview roles show --check                     # and whether the reviewer is ready (free)
llmcrossreview roles set --reviewer claude --model opus --builder codex
```

The reviewer's model is `--model`, else `[reviewer.<name>] model`, else your own default: the
model you picked with `/model` in Claude Code, or `model` in `~/.codex/config.toml`. Every paid
send shows the exact model at approval, and a Claude alias like `opus` is resolved to its full
id first.

To let an agent carry items through their rounds while you are away, approve several sends
ahead of time with `llmcrossreview grant create` (terminal; `--permanent` for one that never
expires; `--check-in-after` and `--max-rounds` bound how many rounds it carries before you
confirm more in chat), and see what to build next with `llmcrossreview items` and `next`. One skill
drives the loop for either builder, Claude Code or Codex; a Codex builder also needs one allow
rule, which `llmcrossreview roles --check` prints: `docs/AUTOMATION.md`.

`prepare` pins HEAD, the diff base and the policy ref to full hashes. It requires a clean tree
and runs every gate, then checks the tree and HEAD again. It refuses to write anything if a gate
fails or the author file has an unfilled, empty, missing, unknown or duplicate section. It then
writes `REVIEW_<item>_c<cycle>_r<round>_<builder>-<reviewer>.request.md` and a `.manifest.json`
next to it. Neither file is ever overwritten; a second run writes `-2`.

| Flag | Effect |
|---|---|
| `--base REV` | diff base for this item (stacked branches); the policy still comes from `project.base` |
| `--gate-run ID` | reuse a `gates run` receipt for the same HEAD, policy, version and a clean tree |
| `--no-verify` | skip the gates; the request says **NOT VERIFIED** |
| `--draft` | preview with unfilled sections allowed; named `.draft`, and phase 2 refuses to send it |
| `--builder X`, `--reviewer Y` | override the roles (`claude` or `codex`) |
| `--allow-same-model` | needed, with policy `same_model = "allow-labelled"`, for one model in both roles |
| `--policy-from head` | read the policy from the branch instead of `project.base` (labelled) |
| `--brief PATH` | a brief outside the repo (brief provider); hashed and embedded |

The round and the previously reviewed commit come from the accepted reviews; the author file
must be for that round. Details: `docs/REVIEW.md` (sending and merging), `docs/CONFIG.md` (the config file),
`docs/REQUEST.md` (what a request contains and the reply protocol), `docs/TRUST.md` (what trust
covers, and what it doesn't).

## Tests

```bash
uv sync
uv run pytest tests/unit -v     # real temporary git repos; no model, no claude/codex CLI
uv run pytest -v                # also tests/host: the host probes
```

Unit tests use a fake `codex` and a fake `claude`, and a guard makes the real CLIs fail if a
unit test reaches them.

`tests/host` runs each probe against the installed CLIs and weakens a reviewer on purpose to
show the confinement probes can fail. No real model is called. Those tests need Linux, git, the
`claude` and `codex` CLIs, and a working Codex sandbox. A missing CLI **skips** its tests, and a
skip is not a pass, so CI runs only `tests/unit`, where any skip fails the job.

On Ubuntu releases that restrict unprivileged user namespaces, the Codex sandbox's `bwrap`
may need an AppArmor profile that allows `userns`.

| Probe | Question |
|---|---|
| `probes/codex_sandbox.py` | Does the real sandbox profile refuse what a Codex reviewer must not touch? |
| `probes/codex_exec.py` | What does the real `codex exec` command send the model, and allow it to do? |
| `probes/codex_instructions.py` | Do repository instructions reach a Codex reviewer? |
| `probes/codex_builder_limits.py` | What can run inside a Codex builder sandbox? |
| `probes/codex_builder_loop.py` | Can a Codex builder drive the loop: sandbox, allow rule, no self-approval? |
| `probes/claude_confinement.py` | What is a Claude reviewer refused? |
| `probes/claude_exec.py` | Does the Claude reviewer's own preflight pass, and does its command line deliver the request? |
| `probes/claude_hook_ask.py` | Does a hook's `ask` override an allow rule? |

## Contributing

Enable the secret scan once per clone (needs [gitleaks](https://github.com/gitleaks/gitleaks)):

```bash
git config core.hooksPath .githooks
```

## License

MIT. See `LICENSE`.
