This is the **implementation review**. Inspect the full branch against the authoritative
spec, standing conventions and declared risk areas. A blocking finding must identify:

1. the exact acceptance criterion or standing convention the current code violates;
2. a reachable product path or public module boundary, using input or persisted state
   that the current contract accepts;
3. a {reproduction} against the reviewed commit and the wrong outcome; and
4. the smallest in-scope fix.

Missing one of those makes the observation non-blocking. Defensive hardening can still
be valuable, but value alone does not make it a release blocker.
