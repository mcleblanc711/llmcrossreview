This is the **remediation review**. Your primary job is to verify the preceding review's
blocking findings against the remediation delta. Use the full branch diff only for the
context needed to assess those fixes and for regressions introduced by them; do not
restart a blank-slate implementation audit or reopen a settled choice without a new
reproduction against the current commit.

A remaining or newly introduced blocker must identify the violated acceptance criterion
or standing convention, a reachable product path or public module boundary, a
{reproduction} against the current commit, the observed wrong outcome, and
the smallest in-scope fix. Otherwise classify it as a non-blocking follow-up.
