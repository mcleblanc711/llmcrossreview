# LLMcrossreview

Bounded, pinned code review where one model builds and another reviews. Either `claude` or
`codex` can take either role.

**Status: early. There is no usable review tool yet.** What exists today is the groundwork:
`docs/HOST-FACTS.md` records what the two CLIs were observed to enforce, and `probes/`
reproduces it.

## Tests

```bash
uv sync
uv run pytest -v
```

The tests run each probe against the installed CLIs, and weaken a reviewer on purpose to
show the confinement probes can fail. No real model is called. They need Linux, git, the
`claude` and `codex` CLIs, and a working Codex sandbox. A missing CLI **skips** its tests,
and a skip is not a pass. CI does not run them for that reason.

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
