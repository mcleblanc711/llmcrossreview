# Turn a brainstorm into a build plan

Share this template in the conversation where you discussed the change. If you
start a new conversation, include the discussion notes. Use this prompt.

> Use the project discussion and this template to turn the brainstorm into a
> build plan. Group the work into milestones with observable exit checks. Break the
> next milestone into tasks that each fit on one branch, with stable IDs, dependencies,
> and pass/fail acceptance criteria. Flag decisions that block work. Write a standalone
> handoff for the first ready task with suggested builder and reviewer models from
> different families, reasoning effort for each, and what the reviewer should verify.

If available, include the target repository's instructions, relevant design notes,
existing backlog, and review configuration.

## Planning instructions

### 1. Recover the project brief

- State the current behavior, the desired outcome, how the owner will recognize
  success, and the scope exclusions. Preserve existing behavior the change depends on.
- Carry forward confirmed decisions with their rationale and source. Reuse existing
  decision IDs. Record tentative ideas and unanswered questions separately, with the
  items they affect. Label repo details that still need to be checked.
- Ask about choices that materially change the plan. Where a repo check or a small
  investigation can settle an uncertainty, give that work a deliverable and an exit
  check. Keep planning work that can proceed independently.

### 2. Draft the milestone map and backlog

- Give each milestone an observable outcome, prerequisite milestones, and an exit
  check. Say what evidence the owner should see at the checkpoint and which decisions
  require their go-ahead. Detail the next milestone and outline later work where the
  design still depends on earlier results.
- Give each item one reviewable outcome that fits on one branch. Prefer a small
  end-to-end slice where feasible. Keep a change and the checks that prove it
  together. For changes to stored data, public contracts, or deployment, include the
  compatibility, rollout, and recovery checks the item actually needs.
- Give items stable IDs such as `M1-001` and list them in dependency order. Use item
  IDs for dependencies and check for missing IDs and cycles. Identify work that can
  run in parallel and shared files, interfaces, or migrations that require coordination.

#### Fields for each item

| Field | What to write |
| --- | --- |
| ID, milestone, title | Stable ID, parent milestone, and a short action title |
| Outcome and scope | Behavior to deliver, affected surfaces if known, and scope boundaries |
| Dependencies and readiness | Prerequisite item IDs and any unresolved decision or repo fact that blocks the item |
| Acceptance and verification | Observable pass/fail conditions and how to demonstrate each one |
| References | Confirmed decision IDs, relevant conversation decisions, or repo docs |
| Priority and size | Relative urgency and estimated size when the backlog tracks them |
| Builder and reviewer | Different model families for implementation and independent review |
| Model and effort suggestions | Suggested model or family, reasoning effort for each role, and a short rationale |
| Review focus | The claims the reviewer should try to falsify and the evidence to look for |

Use the owner's available models where supplied. Otherwise recommend a family and
effort without guessing an exact model ID. Calibrate effort to the work. A narrow
change with established patterns usually needs less effort than a migration,
concurrency change, or compatibility boundary. Treat the suggestions as advice
and account for the tools and models available in the target repository.

### 3. Write one implementation handoff

For the first ready item, write a standalone brief using the item's ID. Include the
goal, prerequisites, applicable decisions, starting points in the repo, scope
boundaries, acceptance checks, model and effort suggestions, and review focus. Include
the checks a fresh builder should perform on the repo before relying on any unverified
details. Write later handoffs as their items become ready.

For each implementation item, the builder records what shipped, the checks actually
run, deliberate choices, and remaining risks. Run the repository's configured checks
and give the independent reviewer the exact commit, the acceptance criteria, and the
evidence. The builder reproduces findings before fixing them and records what they
did about each one. Apply the repository's rules for further review and approval.
At the milestone checkpoint, summarize the shipped items, exit-check evidence, and
decisions or follow-ups that affect the next milestone.

### 4. Export after the plan is agreed

For an independent review of the draft plan, give a second model the project brief,
milestone map, and backlog. Ask it to flag missing prerequisites, overlapping scope,
and acceptance criteria a builder cannot verify. Resolve findings before export.

Use the target repo's existing spec format. Generate the export from the agreed plan
and carry over the same IDs, acceptance checks, and decision references.

## Use the plan with LLMcrossreview

The current automated workflow pairs a Claude builder with a Codex reviewer.
Reviewer model and effort come from the local review settings. Standing grants
apply to the settings they were approved for. The review contract covers the full
item in round one, remediation in round two, and a stopping rule from round three.
Run `merge-check` after approval.

- **CSV backlog.** Match the repo's existing headers and check the mappings in
  `.llmcrossreview.toml`. The stock CSV preset uses
  `ID,Task,Description,Acceptance Criteria,Status,Dependency,Reference`.
  Use one row per item in dependency order, the repo's initial status (or
  `Not Started` for a new backlog), and the repo's separator for multiple
  dependencies (or semicolons for a new backlog). If the repo uses a decision CSV,
  reuse or add the cited decision IDs there. Put scope boundaries in the description
  and the pass/fail conditions in acceptance. Keep model and effort suggestions
  in the handoff.
- **Markdown briefs.** Use one Markdown file per item at `<spec.dir>/<ID>.md`. Name
  and zero-pad IDs so filenames sort in build order. If you add TOML front matter
  between `+++` lines, use only `title`, `builder`, and `reviewer`, with role values
  `claude` and `codex` as applicable. Put dependencies, acceptance checks, and effort
  suggestions in the body.

The CSV and brief providers follow row order and filename order, respectively.
`llmcrossreview next` uses that order, so keep unresolved blockers visible when
selecting an item to build.

See [spec configuration](CONFIG.md), [the bounded review workflow](REVIEW.md), and
[item ordering and automation](AUTOMATION.md).
