# Trust

Gates are arbitrary commands from a config file, so they run only after you have seen them and
approved them.

- `llmcrossreview trust show` prints everything executable in the policy config: each gate's
  argv, env, cwd, condition and timeout, and `project.base`. It also prints their digest and
  whether that digest is trusted.
- `llmcrossreview trust approve` prints the same text **on the controlling terminal**
  (`/dev/tty`) and approves only if you type `trust` there. Piped stdin cannot answer, and with
  no controlling terminal the command refuses.
- `llmcrossreview trust revoke` forgets the approval for this repository.

Approvals are kept in `$XDG_CONFIG_HOME/llmcrossreview/trust.toml` (default
`~/.config/llmcrossreview/trust.toml`). There is one entry per repository, keyed by the real git
common directory, so all worktrees of a clone share it. **Any change to the executable config
produces a different digest, which is not trusted**, so gates refuse to run until you approve
again. Going back to an earlier config also needs approval again.

## Approval of paid and hard-to-undo actions

`trust` covers gates. Sending a paid review and reassigning locked roles need their own
approval, each time, bound to the exact inputs. See `docs/REVIEW.md`.

## Limits

- **Trust covers command strings, not what they execute.** Approving `["make", "test"]`
  approves whatever the Makefile says when it runs. List such files in `policy.watch_paths`, so
  a branch that edits them gets that shown at the top of its review request.
- The policy comes from the policy ref (`project.base`), so a branch can't change its own gates.
  But the policy ref is whatever that branch says when `prepare` runs.
- The terminal confirmation stops an agent from approving by accident. A process that
  allocates its own pseudo-terminal can still answer it (see `docs/HOST-FACTS.md`), so this is
  not a security boundary. The operator and machine are trusted. The guard is against mistakes
  by cooperating agents.
- Project config can't set approval rules or pass the environment through; when those exist,
  only user config can set them. Gates inherit your environment, plus the `env` the policy
  sets.
