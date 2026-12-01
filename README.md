# LLMcrossreview

Bounded, pinned code review where one model builds and another reviews. Either `claude` or
`codex` can take either role.

**Status: phase 1 — `prepare` works, nothing is sent yet.** The tool writes a complete, pinned
review request and its manifest, for free. Sending it to a reviewer and checking the answer
(`review run`) is phase 2. `docs/HOST-FACTS.md` records what the two CLIs were observed to
enforce; `probes/` reproduces it.

## Install

```bash
uv tool install git+https://github.com/mcleblanc711/llmcrossreview   # or: uv sync, then uv run
```

Python 3.11+, Linux, git. The core has no dependencies outside the standard library.

## Use

```bash
llmcrossreview init --preset python --spec csv     # writes .llmcrossreview.toml; commit it on main
echo ".llmcrossreview/" >> .gitignore               # artifacts must not dirty the tree
llmcrossreview trust show                           # what the gates will run
llmcrossreview trust approve                        # in your own terminal; confirms at /dev/tty
llmcrossreview gates run                            # inner loop; stops at the first failure
llmcrossreview author init ITEM --round 1           # .llmcrossreview/author/ITEM_c1_r1.md
#   ...fill every section of the author file...
llmcrossreview review prepare ITEM --author .llmcrossreview/author/ITEM_c1_r1.md
```

`prepare` pins HEAD, the diff base and the policy ref to full hashes. It requires a clean tree
and runs every gate, then checks the tree and HEAD again. It refuses to write anything if a gate
fails or the author file has an unfilled, empty, missing, unknown or duplicate section. It then
writes `REVIEW_<item>_c<cycle>_r<round>_<builder>-<reviewer>.request.md` and a `.manifest.json`
next to it. Neither file is ever overwritten; a second run writes `-2`.

| Flag | Effect |
|---|---|
| `--base REV` | diff base for this item (stacked branches); the policy still comes from `project.base` |
| `--previous-reviewed C` | round 2+: the commit the last review examined (an ancestor of HEAD) |
| `--gate-run ID` | reuse a `gates run` receipt for the same HEAD, policy, version and a clean tree |
| `--no-verify` | skip the gates; the request says **NOT VERIFIED** |
| `--draft` | preview with unfilled sections allowed; named `.draft`, and phase 2 refuses to send it |
| `--builder X`, `--reviewer Y` | override the roles (`claude` or `codex`) |
| `--allow-same-model` | needed, with policy `same_model = "allow-labelled"`, for one model in both roles |
| `--policy-from head` | read the policy from the branch instead of `project.base` (labelled) |
| `--brief PATH` | a brief outside the repo (brief provider); hashed and embedded |

The round comes from the author file. Details: `docs/CONFIG.md` (the config file),
`docs/REQUEST.md` (what a request contains and the reply protocol), `docs/TRUST.md` (what trust
covers, and what it doesn't).

## Tests

```bash
uv sync
uv run pytest tests/unit -v     # real temporary git repos; no model, no claude/codex CLI
uv run pytest -v                # also tests/host: the host probes
```

`tests/host` runs each probe against the installed CLIs and weakens a reviewer on purpose to
show the confinement probes can fail. No real model is called. Those tests need Linux, git, the
`claude` and `codex` CLIs, and a working Codex sandbox. A missing CLI **skips** its tests, and a
skip is not a pass, so CI runs only `tests/unit`, where any skip fails the job.

On Ubuntu releases that restrict unprivileged user namespaces, the Codex sandbox's `bwrap`
may need an AppArmor profile that allows `userns`.

| Probe | Question |
|---|---|
| `probes/codex_sandbox.py` | What is a Codex reviewer refused? |
| `probes/codex_instructions.py` | Do repository instructions reach a Codex reviewer? |
| `probes/codex_builder_limits.py` | What can run inside a Codex builder sandbox? |
| `probes/claude_confinement.py` | What is a Claude reviewer refused? |
| `probes/claude_hook_ask.py` | Does a hook's `ask` override an allow rule? |

## Contributing

Enable the secret scan once per clone (needs [gitleaks](https://github.com/gitleaks/gitleaks)):

```bash
git config core.hooksPath .githooks
```

## License

MIT. See `LICENSE`.
