# The review request and its manifest

`llmcrossreview review prepare` writes two files into `.llmcrossreview/requests/`:

- `REVIEW_<item>_c<cycle>_r<round>_<builder>-<reviewer>.request.md`, the request, and
- `REVIEW_<item>_c<cycle>_r<round>_<builder>-<reviewer>.manifest.json`, its pins.

Both are created exclusively. An existing name gets `-2`, `-3`, and nothing is overwritten. A
`--draft` request is named `.request.draft.md`, and its manifest has `"draft": true`.

## Request layout

1. **Header**: item, cycle and round; builder and reviewer, each with its source (`SAME-MODEL`
   when they match); contract id and digest; tool version; request HEAD, pinned diff base and
   policy ref (full hashes); the verification state; and the SHA-256 of everything below the
   header. The header ends at `<!-- llmcrossreview:header-end -->`.
2. **Policy and spec changes on this branch**: any branch edit to the config, the policy text
   files or `watch_paths`; changed acceptance criteria or cited decisions; and any `BOOTSTRAP` or
   `POLICY FROM HEAD` label.
3. The reviewer's role.
4. Round 2+: **Previous review and remediation delta** (the reviewed commit and the diffstat
   from it to HEAD).
5. **Review-round contract** (`bounded-rounds@1`): round 1 is the broad implementation review,
   round 2 verifies remediation, and from round 3 approval is required unless a five-part bar is
   met. Every round carries three scope tests: threat model, branch causality and reviewed
   revision.
6. **Evidence standard**, by reviewer. Codex reproduces by execution. Claude gives a static
   trace (file:line, reachable path, concrete input, observed vs required), labelled "not
   executed". Either way the builder reproduces each finding before fixing it.
7. Project context, the pins again, gate status (`SKIPPED` gates are never a pass; a gate the
   policy ref would run but HEAD skips is flagged), the authoritative spec and decisions,
   standing conventions, the author sections, what changed, and the output format.
8. The remediation diff (round 2+) and the full branch diff. Both are embedded in full and never
   truncated; a request over 2 MB gets a warning.
9. Last line: `Request end marker: <nonce>`.

## Reply protocol

The reviewer's reply must open with exactly:

```
Reviewed commit: <full hash>
Verdict: APPROVE | CHANGES REQUESTED | INSUFFICIENT EVIDENCE
Request end marker: <the nonce>
```

`review run` checks replies; the full acceptance rules are in `docs/REVIEW.md`.

## Manifest

Later steps read pins from the manifest, never by searching the Markdown: the embedded diff can
contain lines that look like the header. Fields: `schema`, `tool_version`, `created_at`, `draft`,
`item`, `cycle`, `round`, `roles` (adapter and source for each, `same_model`,
`builder_verified: false`), `contract` (id, digest), `head`, `diff_base` (ref, commit),
`previous_reviewed`, `policy` (source, ref, commit, digest, exec digest, label),
`policy_changes`, `spec` (source, sha256, what changed on the branch), `verification` (state
`gates-passed` / `gates-none` / `not-verified` / `draft`, gate run id), `author` (path,
sha256), `request` (path, sha256 of the whole file, content sha256, bytes), `end_marker` and
`warnings`.

## Gate runs

`llmcrossreview gates run` writes `.llmcrossreview/gates/<run-id>/`. It holds one full log per
gate (output goes straight to the file, and the exit status comes from the process, never
through a pipe) and a `receipt.json`. `prepare --gate-run <run-id>` reuses a receipt only when
all of these hold: it was made by this tool version, at this HEAD, under this policy digest; the
tree was clean before and after; every gate passed; and the tree is clean now.
