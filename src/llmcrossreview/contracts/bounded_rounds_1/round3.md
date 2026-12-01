This is a **post-remediation review; the stopping rule is active**. This is not another
blank-slate audit. Confirm the prior blockers and remediation first. Approval is required
when those blockers are closed unless the current commit still has a release-blocking
failure that satisfies every item below:

1. Quote the exact acceptance criterion or standing convention that is violated.
2. Name the reachable product path or public module boundary. Use input or persisted
   state the current contract accepts -- not arbitrary monkeypatching, a deliberately
   trusted injection boundary, a hypothetical external consumer, or a new requirement.
3. Give a {reproduction} against the current reviewed commit, including the
   concrete input/state, observed result and required result.
4. Explain the user, data-integrity, security or cost impact and why existing
   tests/gates do not already rule it out.
5. Give the smallest fix that stays inside this item's scope.

If any item is missing, the observation is non-blocking. Put useful out-of-scope
hardening in a proposed backlog follow-up with a one-sentence acceptance criterion, and
do **not** withhold approval for it. A theoretically possible edge case is not by itself
a reason to continue the review loop.
