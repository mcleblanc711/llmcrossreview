# `.llmcrossreview.toml`

Unknown keys are errors, reported with their dotted path. Paths are relative to the repository
root and may not leave it. Nothing assumes a language: gates are argument arrays you declare,
and `llmcrossreview init --preset` only seeds the file.

**Where it is read from.** Gates, roles, the contract, the context and conventions files, the
column map and the artifact directory come from the **policy ref** (`project.base`, pinned to a
full hash), not from the branch under review. A branch that edits any of them, or a
`watch_paths` file, gets those edits listed near the top of its request. If there is no config at
the policy ref, `--policy-from head` is the only route, and the request is labelled `BOOTSTRAP`.

```toml
requires = ">=0.1,<0.2"          # version range of llmcrossreview this config needs
contract = "bounded-rounds@1"    # immutable review contract
# gates_none = true              # required, and stated in the request, when there are no gates

[project]
name = "example"
base = "origin/main"             # the policy ref; also the default diff base

[roles]                          # each "claude" or "codex"
builder = "claude"
reviewer = "codex"
same_model = "refuse"            # or "allow-labelled" (still needs --allow-same-model)

[review]
context_file = "docs/PROJECT_CONTEXT.md"
conventions_files = ["docs/review/threat-model.md"]

[[review.author_sections]]       # default: decisions, risks, dispositions (from round 2)
id = "decisions"
heading = "Deliberate choices / out of scope"
guidance = "Optional hint written into the author file."

[[review.author_sections]]
id = "dispositions"
heading = "Prior findings and remediation"
from_round = 2

[artifacts]
dir = ".llmcrossreview"          # must be git-ignored

[spec]
provider = "csv"                 # or "brief"
path = "docs/backlog/backlog.csv"
decisions_path = "docs/backlog/decisions.csv"
id_pattern = '[A-Z][A-Z0-9]*-[0-9]{3,4}'
decision_pattern = '\bD\d+\b'    # whole match is the decision id; D100 is D100
decision_fields = ["references"] # logical columns scanned for decision ids

[spec.columns]                   # logical name -> CSV header
id = "ID"
title = "Task"
description = "Description"
acceptance = "Acceptance Criteria"
status = "Status"                # optional
depends = "Dependency"           # optional
references = "Reference"         # optional
group = "Epic"                   # optional; shown after the item id
builder = "Builder"              # optional item declaration of a role
reviewer = "Reviewer"            # optional

[spec.decision_columns]          # defaults shown
id = "Decision ID"
text = "Decision"
status = "Status"
rationale = "Rationale"

[spec.vocabularies]
status = ["Not Started", "In Review", "Done"]   # optional

[[gates]]
name = "pytest"
run = ["uv", "run", "pytest", "-q"]   # argument array, never a shell string
timeout_s = 1500                      # default 3600; the whole process group is killed
env = { HYPOTHESIS_PROFILE = "dev" }  # set over the inherited environment

[[gates]]
name = "frontend-test"
run = ["npm", "test"]
cwd = "frontend"
when = { path_exists = "frontend/package.json" }   # otherwise SKIPPED, never a pass

[policy]
watch_paths = ["Makefile", "pyproject.toml", "frontend/package.json"]

[reviewer.codex]                      # all optional
model = "gpt-6.2-sol"                 # else `model` in your Codex config
effort = "high"                       # else `model_reasoning_effort`, else the model's default
timeout_s = 1800                      # default 1800
readable_ignored = [".venv"]          # the only ignored or untracked paths it may read

[reviewer.claude]                     # all optional
model = "opus"                        # an alias or full id; else your /model default
effort = "high"                       # else your Claude Code effort level, else the model's
timeout_s = 1800                      # default 1800

[merge]
post_approval_paths = ["CHANGELOG.md", "docs/handoff/"]   # may change after an approval
```

## Reviewer and merge settings

`llmcrossreview roles set --builder codex --reviewer claude --model opus` edits `[roles]` and
`[reviewer.<name>]` for you; `llmcrossreview roles` shows what is in effect and where each
value comes from. See `docs/REVIEW.md`, "Choosing the reviewer".

`readable_ignored` (Codex only: the Claude reviewer sees only tracked files) widens what the reviewer can read, so it comes from the policy ref and is
shown when you approve a run. Each entry is a file or directory, matched against what git
lists. An entry inside a directory git sees as wholly untracked is refused, as is anything
that would expose the artifact directory. Built-in secret names stay denied inside it.

`post_approval_paths` entries are an exact file, or `dir/` for everything under a directory.
There are no patterns. An entry may not cover the config, the context or conventions files, a
watched path, or the spec: the item's status cell in the CSV backlog is the only part of the
spec that may change after approval. See `docs/REVIEW.md`.

## Brief provider

```toml
[spec]
provider = "brief"
dir = "docs/briefs"      # the brief for item ID is docs/briefs/<ID>.md at HEAD
```

Item ids are free-form (letters, digits, `.`, `_`, `-`). A brief may open with TOML front
matter between `+++` lines; the only keys are `title`, `builder` and `reviewer`. The body is
quoted into the request. `review prepare --brief PATH` takes a brief from outside the
repository. The request embeds it with its SHA-256 and says it is not version-controlled.

## Roles

Precedence: `--builder`/`--reviewer`, then the item's declaration (brief front matter, or the
optional CSV columns), then `[roles]`. A role no source sets is refused. A branch that changes
its own item's declared roles relative to the policy ref is refused unless a flag settles it.
The request and manifest record each role and its source. The builder's identity is declared,
not verified.

## Spec changes on a branch

The spec is read at HEAD. If the acceptance criteria, the brief or a cited decision differ at
the policy ref, the request lists that near the top and shows both versions. An item that
doesn't exist at the policy ref is noted as new.
