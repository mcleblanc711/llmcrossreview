Check three scope tests before arguing severity:

- **Threat model.** A reproduction that requires a malicious operator or deliberately
  hostile local machine is not a blocker here. Ordinary local I/O failures remain in scope.
  Monkeypatching is a test technique, not a trust classification: say which reachable
  condition it simulates.
- **Branch causality.** If the same finding applies to code already on the pinned diff base,
  and this branch neither depends on it nor materially increases its reachability or impact,
  it is a pre-existing condition. Propose the backlog row; do not withhold approval. If the
  branch does amplify it, state the before/after exposure as part of the reproduction.
- **Reviewed revision.** State the commit hash you actually examined. If it is not this
  request's pinned `HEAD`, say so and stop: the round is void and will be regenerated.

A non-blocking classification is not a dismissal. Preserve useful observations as backlog
candidates with a one-sentence acceptance criterion.
