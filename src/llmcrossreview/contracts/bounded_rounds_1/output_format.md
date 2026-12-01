Your reply must open with exactly these three lines, in this order, with nothing before them:

    Reviewed commit: <the full hash you examined>
    Verdict: <APPROVE | CHANGES REQUESTED | INSUFFICIENT EVIDENCE>
    Request end marker: <the value on the last line of this request>

1. **Reviewed commit** — the exact hash you examined, first, before anything else. If it
   is not this request's `HEAD`, stop there and say so: the round is void.
2. **Verdict** — APPROVE, CHANGES REQUESTED, or INSUFFICIENT EVIDENCE if you could not
   examine enough of the request or the code to decide.{late_round_verdict}
3. **Request end marker** — copied from the last line of this request, which shows you read
   it to the end.

Then, after a blank line:

4. **Prior findings** — for a remediation round, mark each prior blocker CLOSED or OPEN
   with evidence from the current commit; otherwise write "first review".
5. **Blocking findings** — each must include the violated acceptance criterion or
   standing convention, reachable path, {reproduction} against the reviewed
   commit, observed and required outcomes, impact, and minimal in-scope fix. No
   speculative hardening: if the required evidence is absent, it is not blocking. State
   for each that it is within the threat model and is introduced or materially amplified
   by this branch. If monkeypatching is used, name the reachable condition it simulates.
6. **Non-blocking observations / backlog candidates** — clearly separated. For useful
   out-of-scope hardening, propose a backlog title and one-sentence acceptance criterion.
7. For each risk area listed above, one line on whether it is actually safe and why.
