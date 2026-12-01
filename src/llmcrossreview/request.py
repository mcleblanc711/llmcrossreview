"""`review prepare`: assemble a pinned review request and its manifest. No reviewer is called.

HEAD, the diff base and the policy ref are resolved once to full hashes, and every range and
check uses those hashes. The gates run against the working tree while the diff comes from
HEAD, so the tree must be clean before the gates and still clean, at the same HEAD, after them.
``--no-verify`` and ``--draft`` skip the gates and say so in the request instead of going quiet.

The request embeds full diffs and is never truncated. Its last line carries a nonce the reviewer
must echo. The manifest beside it records every pin, so later steps read the pins from there and
never by searching the Markdown (the embedded diff can contain look-alike lines).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
import hashlib
import json
from pathlib import Path
import secrets
import shlex

from . import __version__, contracts
from . import author as author_mod
from . import cycle as cycle_mod
from . import gates as gates_mod
from . import roles as roles_mod
from . import trust as trust_mod
from .errors import LLMCrossreviewError
from .gitx import Git
from .policy import Policy, branch_policy_changes, executable_digest, load_policy
from .records import ItemRecords
from .spec import SpecView, load_spec

HEADER_END = "<!-- llmcrossreview:header-end -->"
END_MARKER_PREFIX = "Request end marker: "
LARGE_REQUEST_BYTES = 2_000_000
DIRTY_LIST_LIMIT = 10


@dataclass(frozen=True)
class PrepareOptions:
    item: str
    author_path: Path
    diff_base: str | None = None
    gate_run: str | None = None
    no_verify: bool = False
    draft: bool = False
    builder: str | None = None
    reviewer: str | None = None
    allow_same_model: bool = False
    policy_from: str = "base"
    brief_path: Path | None = None


@dataclass(frozen=True)
class PrepareResult:
    request_path: Path
    manifest_path: Path
    manifest: dict[str, object]
    roles: roles_mod.Roles
    policy: Policy
    warnings: tuple[str, ...] = field(default_factory=tuple)
    gate_run: gates_mod.GateRun | None = None


class GateFailure(LLMCrossreviewError):
    """Gates failed, so no request was written. Carries the run for the caller to show."""

    def __init__(self, message: str, gate_run: gates_mod.GateRun) -> None:
        super().__init__(message)
        self.gate_run = gate_run


# -- checks ported from the source generator ----------------------------------------------


def require_clean_tree(git: Git, *, when: str) -> None:
    """Refuse to verify a tree whose state the diff will not show."""
    dirty = git.dirty_paths()
    if not dirty:
        return
    shown = "\n".join(f"  {entry}" for entry in dirty[:DIRTY_LIST_LIMIT])
    if len(dirty) > DIRTY_LIST_LIMIT:
        shown += f"\n  ... and {len(dirty) - DIRTY_LIST_LIMIT} more"
    raise LLMCrossreviewError(
        f"The working tree is not clean {when}, so the gates would run against code that is "
        f"not in the diff:\n{shown}\n\nCommit or stash, then re-run. --no-verify writes the "
        "request anyway, with a banner saying the gates were not run."
    )


def reviewed_revision(git: Git, previous: str | None, *, head: str) -> str | None:
    """Validate the commit the preceding accepted review examined.

    It must be an ancestor of the pinned HEAD (not a fresh ``HEAD`` lookup) and differ from it.
    """
    if previous is None:
        return None
    reviewed = git.resolve_commit(previous, label="the previously reviewed commit")
    if reviewed == head:
        raise LLMCrossreviewError(
            "the last accepted review examined HEAD itself, so there is no remediation delta "
            "to review."
        )
    if not git.is_ancestor(reviewed, head):
        raise LLMCrossreviewError(
            f"the last accepted review examined {reviewed[:12]}, which must be an ancestor of "
            "HEAD; it does not describe this branch's remediation history (was it rebased or "
            "amended?)."
        )
    return reviewed


def check_round(where: cycle_mod.Position, item: str, *, cycle: int, round_number: int) -> None:
    """The author file's cycle and round must be the ones the records say come next."""
    if (cycle, round_number) != (where.cycle, where.round):
        raise LLMCrossreviewError(
            f"the author file is for cycle {cycle} round {round_number}, but the accepted "
            f"reviews of {item} say the next is cycle {where.cycle} round {where.round}. "
            "`llmcrossreview author init` with no --cycle or --round creates the right file."
        )


# -- rendering ----------------------------------------------------------------------------


def _gate_lines(gate_run: gates_mod.GateRun) -> list[str]:
    lines = []
    for result in gate_run.results:
        argv = shlex.join(result.argv)
        if result.status == gates_mod.SKIPPED:
            line = f"- `{result.name}` — **SKIPPED** ({result.reason}); not a pass"
            if result.base_would_run:
                line += ". **The policy ref would run this gate; HEAD skips it.**"
        else:
            line = (
                f"- `{result.name}` — **{result.status.lower() if result.ok else result.status}**"
                f" ({result.duration_s:.1f}s): `{argv}`"
            )
            if result.log:
                line += f"; log `{result.log}`"
        lines.append(line)
    return lines


def _gate_env_lines(policy: Policy) -> list[str]:
    lines = []
    for gate in policy.config.gates:
        if gate.env:
            pairs = ", ".join(f"`{key}={value}`" for key, value in gate.env)
            lines.append(f"- `{gate.name}` ran with {pairs} set by the policy, not the shell.")
        if gate.cwd:
            lines.append(f"- `{gate.name}` ran in `{gate.cwd}/`.")
    return lines


def _spec_section(view: SpecView) -> list[str]:
    item = view.head
    out = ["## Authoritative spec", "", item.spec_markdown, ""]
    if item.decisions:
        out += ["Decisions this item is bound by:", ""]
        for decision in item.decisions:
            out += [decision.render(), ""]
    if item.missing_decisions:
        out += [
            "Cited but not found in the decisions file: "
            + ", ".join(f"`{key}`" for key in item.missing_decisions)
            + ".",
            "",
        ]
    if view.new_on_branch:
        out += [
            f"> **This item does not exist at the policy ref (`{view.base_commit}`).** Its "
            "spec was added on this branch.",
            "",
        ]
    elif view.changes and view.base is not None:
        out += [
            f"> **This branch changed {', '.join(view.changes)}.** The spec above is HEAD's. "
            f"At the policy ref (`{view.base_commit}`) it read:",
            "",
            view.base.spec_markdown,
            "",
        ]
        if view.base.decisions:
            out += ["Decisions at the policy ref:", ""]
            for decision in view.base.decisions:
                out += [decision.render(), ""]
    return out


def _policy_changes_section(policy: Policy, changed: list[str], view: SpecView) -> list[str]:
    out = ["## Policy and spec changes on this branch", ""]
    if policy.label:
        out += [f"> **{policy.label}**", ""]
    if not changed and not view.changes and not view.new_on_branch:
        out += ["None: no policy file, watched path, acceptance criterion or cited decision "
                "changed on this branch.", ""]  # fmt: skip
        return out
    if changed:
        watched = set(policy.config.watch_paths)
        out += [
            "This branch changes files that decide how it is reviewed. The policy in this "
            "request was read from "
            + ("the policy ref, not from these versions:" if policy.source == "base" else
               "HEAD, so these versions are in force:"),
            "",
        ]  # fmt: skip
        out += [f"- `{path}`" + (" (watched path)" if path in watched else "") for path in changed]
        out.append("")
    if view.new_on_branch:
        out += ["- The item's spec does not exist at the policy ref; it was added here.", ""]
    for change in view.changes:
        out.append(f"- The item's {change} differ from the policy ref; both are shown below.")
    if view.changes:
        out.append("")
    return out


def render(
    *,
    git: Git,
    policy: Policy,
    contract: contracts.Contract,
    view: SpecView,
    roles: roles_mod.Roles,
    author: author_mod.AuthorFile,
    head: str,
    base_ref: str,
    base: str,
    reviewed: str | None,
    verification: str,
    gate_status: list[str],
    policy_changes: list[str],
    nonce: str,
    draft: bool,
) -> tuple[str, str]:
    """Return (header, body). The header names the body's SHA-256."""
    config = policy.config
    round_number = author.round
    values = contract.evidence_values(roles.builder.adapter, roles.reviewer.adapter)
    branch = git.branch_name()
    branch_range = f"{base}...{head}"
    diffstat = git.diffstat(branch_range).rstrip()
    names = git.changed_names(branch_range)
    diff = git.diff(branch_range)

    body: list[str] = []
    if draft:
        body += [
            "> **DRAFT.** This is a preview for the author. It is not a review request and "
            "must not be sent: `run` refuses it.",
            "",
        ]
    body += _policy_changes_section(policy, policy_changes, view)
    if roles.same_model:
        body += [
            f"> **SAME-MODEL.** Builder and reviewer are both {roles.builder.name}. This is "
            "not a cross-model review.",
            "",
        ]
    body += [contract.render("role.md", **values), ""]

    remediation_diff = ""
    remediation_range = ""
    if reviewed is not None:
        remediation_range = f"{reviewed}..{head}"
        remediation_diff = git.diff(remediation_range)
        remediation_stat = git.diffstat(remediation_range).rstrip()
        body += [
            "## Previous review and remediation delta",
            "",
            f"The preceding review examined commit `{reviewed}`. Review request HEAD",
            f"`{head}` against that exact baseline before considering any new finding.",
            "",
            "```",
            remediation_stat or "(no committed remediation delta)",
            "```",
            "",
        ]

    group = f" ({view.head.group})" if view.head.group else ""
    body += [
        "## Review-round contract",
        "",
        contract.round_policy(round_number, **values),
        "",
        "## Evidence standard",
        "",
        contract.render("evidence.md", **values),
        "",
        "## Project context",
        "",
        policy.context.rstrip("\n")
        if policy.context
        else "(No project context file is configured.)",
        "",
        f"This is **{view.head.id}**{group} on branch `{branch}`.",
        "",
        f"- **Request HEAD:** `{head}`",
        f"- **Pinned diff base:** `{base}` (resolved from `{base_ref}`)",
        f"- **Branch inspection:** `git diff {branch_range}`",
        "",
        "Every diff in this request was generated from those two hashes. **State the commit",
        "you examined before your verdict.** If it is not the request HEAD above, the round is",
        "void and will be regenerated -- say so and stop rather than reporting against another",
        "tree.",
        "",
        "## Toolchain gate status",
        "",
        *gate_status,
        "",
    ]
    body += _spec_section(view)

    body += ["## Standing conventions this branch must honor", ""]
    if policy.conventions:
        for _path, text in policy.conventions:
            body += [text.rstrip("\n"), ""]
    else:
        body += ["(No conventions files are configured.)", ""]

    for section_id, text in author.sections:
        section = config.section(section_id)
        assert section is not None
        shown = text
        if section_id in author.unfilled or not text.strip():
            shown = text or "(unfilled in this draft)"
        body += [f"## {section.heading}", "", shown, ""]

    body += [
        "## What changed",
        "",
        "```",
        diffstat,
        "```",
        "",
        f"{len(names)} file(s) changed.",
        "",
        "## Output format",
        "",
        contract.output_format(round_number, **values),
        "",
    ]
    if reviewed is not None:
        body += [
            f"# Remediation diff (`git diff {remediation_range}`)",
            "",
            remediation_diff.rstrip("\n"),
            "",
        ]
    body += [
        f"# Full branch diff for context only (`git diff {branch_range}`)",
        "",
        diff.rstrip("\n"),
        "",
        f"{END_MARKER_PREFIX}{nonce}",
    ]
    body_text = "\n".join(body) + "\n"
    body_sha = hashlib.sha256(body_text.encode("utf-8", "surrogateescape")).hexdigest()

    title = f"# Cross-model review request — {config.project_name} {view.head.id}"
    if round_number > 1:
        title += f" (round {round_number})"
    if draft:
        title += " — DRAFT"
    policy_where = {
        "base": "read from the policy ref",
        "head": "POLICY FROM HEAD (labelled override)",
        "bootstrap": "BOOTSTRAP (no config at the policy ref; read from HEAD)",
        "file": "POLICY FROM FILE (labelled; not from git)",
    }[policy.source]
    same = " — **SAME-MODEL**" if roles.same_model else ""
    header = [
        title,
        "",
        f"- **Item:** {view.head.id} — cycle {author.cycle}, round {round_number}",
        f"- **Builder:** {roles.builder.adapter} (from {roles.builder.source}; declared, not "
        f"verified){same}",
        f"- **Reviewer:** {roles.reviewer.adapter} (from {roles.reviewer.source}){same}",
        f"- **Contract:** `{contract.id}` (sha256 `{contract.digest}`)",
        f"- **Tool:** llmcrossreview {__version__}",
        f"- **Request HEAD:** `{head}`",
        f"- **Pinned diff base:** `{base}` (resolved from `{base_ref}`)",
        f"- **Policy ref:** `{policy.ref_commit or '(none)'}` (resolved from "
        f"`{policy.ref_name}`); policy {policy_where}",
        f"- **Verification:** {verification}",
        f"- **Content SHA-256:** `{body_sha}` (everything below the header)",
        "",
        HEADER_END,
        "",
    ]
    return "\n".join(header), body_text


# -- writing ------------------------------------------------------------------------------


def _exclusive_pair(directory: Path, stem: str, suffix: str) -> tuple[Path, Path, object, object]:
    """Open a request file and its manifest with exclusive create; add -2, -3 on collision."""
    for attempt in range(1, 1000):
        name = stem if attempt == 1 else f"{stem}-{attempt}"
        request_path = directory / f"{name}{suffix}"
        manifest_path = directory / f"{name}.manifest.json"
        if manifest_path.exists():
            continue
        try:
            request_handle = request_path.open("xb")
        except FileExistsError:
            continue
        try:
            manifest_handle = manifest_path.open("x", encoding="utf-8")
        except FileExistsError:
            request_handle.close()
            request_path.unlink()
            continue
        return request_path, manifest_path, request_handle, manifest_handle
    raise LLMCrossreviewError(f"too many existing requests named {stem}.")


def prepare(git: Git, options: PrepareOptions, *, policy: Policy | None = None) -> PrepareResult:
    """Prepare one review request. Pass ``policy`` only to inject a labelled file policy."""
    if options.no_verify and options.draft:
        raise LLMCrossreviewError("--no-verify and --draft are mutually exclusive.")
    if options.gate_run and (options.no_verify or options.draft):
        raise LLMCrossreviewError("--gate-run cannot be combined with --no-verify or --draft.")

    head = git.resolve_commit("HEAD", label="HEAD")
    if policy is None:
        policy = load_policy(git, head=head, policy_from=options.policy_from)
    config = policy.config
    contract = contracts.load(config.contract)
    root = gates_mod.artifacts_root(git, config)

    author = author_mod.parse(
        options.author_path, config, item=options.item.strip(), allow_unfilled=options.draft
    )
    base_ref = options.diff_base or config.base
    base = git.resolve_commit(base_ref, label="diff base")
    view = load_spec(
        git,
        config,
        options.item,
        head=head,
        policy_commit=policy.ref_commit,
        brief_path=options.brief_path,
    )
    roles = roles_mod.resolve(
        config,
        view,
        builder=options.builder,
        reviewer=options.reviewer,
        allow_same_model=options.allow_same_model,
    )
    records = ItemRecords(git, view.head.id)
    where = cycle_mod.position(records)
    check_round(where, view.head.id, cycle=author.cycle, round_number=author.round)
    cycle_mod.check_lock(
        where.lock,
        item=view.head.id,
        builder=roles.builder.adapter,
        reviewer=roles.reviewer.adapter,
        contract_id=contract.id,
        contract_digest=contract.digest,
    )
    reviewed = reviewed_revision(git, where.previous_reviewed, head=head)

    warnings: list[str] = []
    gate_run: gates_mod.GateRun | None = None
    if options.draft:
        verification = "DRAFT (gates not run; author sections may be unfilled)"
        gate_status = ["> **DRAFT.** The gates were not run for this preview."]
    elif options.no_verify:
        verification = "NOT VERIFIED (--no-verify)"
        banner = contract.text("not_verified.md")
        if git.dirty_paths():
            banner += "\n>\n" + contract.text("dirty_tree.md")
        gate_status = banner.split("\n")
    else:
        require_clean_tree(git, when="before the gates")
        if config.gates_none:
            verification = "no gates configured (gates_none = true)"
            gate_status = [
                "> **No gates are configured** for this project (`gates_none = true` in the "
                "policy). Nothing was run; no claim is made about tests or types."
            ]
        elif options.gate_run:
            gate_run = gates_mod.validate_receipt(git, policy, options.gate_run, head=head)
            verification = f"gates passed (reused receipt `{gate_run.run_id}`)"
            gate_status = _gate_lines(gate_run) + _gate_env_lines(policy)
        else:
            trust_mod.require_trusted(git, policy)
            gate_run = gates_mod.run(git, policy, head=head, stop_first=False)
            if not gate_run.passed:
                failed = ", ".join(f"{r.name} ({r.reason})" for r in gate_run.failures)
                raise GateFailure(
                    f"{failed} did not pass, so no review request was written. Logs are under "
                    f"{config.artifacts_dir}/gates/{gate_run.run_id}/.",
                    gate_run,
                )
            verification = f"gates passed (run `{gate_run.run_id}`)"
            gate_status = _gate_lines(gate_run) + _gate_env_lines(policy)
        # Again after the gates: the window they ran in is the one that matters.
        require_clean_tree(git, when="after the gates")
        if git.resolve_commit("HEAD", label="HEAD") != head:
            raise LLMCrossreviewError(
                "HEAD changed while the gates were running, so their result does not describe "
                "one immutable revision. Re-run prepare."
            )

    changed = branch_policy_changes(git, policy, head)
    if not git.changed_names(f"{base}...{head}"):
        warnings.append(f"{base[:12]}...{head[:12]} is empty: is the branch based on {base_ref}?")

    nonce = secrets.token_hex(16)
    header, body = render(
        git=git,
        policy=policy,
        contract=contract,
        view=view,
        roles=roles,
        author=author,
        head=head,
        base_ref=base_ref,
        base=base,
        reviewed=reviewed,
        verification=verification,
        gate_status=gate_status,
        policy_changes=changed,
        nonce=nonce,
        draft=options.draft,
    )
    data = (header + "\n" + body).encode("utf-8", "surrogateescape")
    if len(data) > LARGE_REQUEST_BYTES:
        warnings.append(
            f"the request is {len(data):,} bytes; a reviewer may not read all of it. It was "
            "not truncated."
        )

    requests_dir = root / "requests"
    requests_dir.mkdir(parents=True, exist_ok=True)
    stem = f"REVIEW_{view.head.id}_c{author.cycle}_r{author.round}_{roles.pair}"
    suffix = ".request.draft.md" if options.draft else ".request.md"
    request_path, manifest_path, request_out, manifest_out = _exclusive_pair(
        requests_dir, stem, suffix
    )
    manifest: dict[str, object] = {
        "schema": 1,
        "tool_version": __version__,
        "created_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "draft": options.draft,
        "item": view.head.id,
        "cycle": author.cycle,
        "round": author.round,
        "roles": {
            "builder": {"adapter": roles.builder.adapter, "source": roles.builder.source},
            "reviewer": {"adapter": roles.reviewer.adapter, "source": roles.reviewer.source},
            "same_model": roles.same_model,
            "builder_verified": False,
        },
        "contract": {"id": contract.id, "digest": contract.digest},
        "head": head,
        "diff_base": {"ref": base_ref, "commit": base},
        "previous_reviewed": reviewed,
        "policy": {
            "source": policy.source,
            "ref": policy.ref_name,
            "commit": policy.ref_commit,
            "digest": policy.digest,
            "exec_digest": executable_digest(config),
            "label": policy.label,
        },
        "policy_changes": changed,
        "spec": {
            "source": view.head.source,
            "sha256": view.head.spec_sha256,
            "changed_on_branch": list(view.changes),
            "new_on_branch": view.new_on_branch,
        },
        "verification": {
            "state": "draft"
            if options.draft
            else "not-verified"
            if options.no_verify
            else "gates-none"
            if config.gates_none
            else "gates-passed",
            "gate_run": gate_run.run_id if gate_run else None,
            "summary": verification,
        },
        "author": {
            "path": str(author.path),
            "sha256": author.sha256,
            "unfilled": list(author.unfilled),
        },
        "request": {
            "path": str(request_path.relative_to(git.root)),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content_sha256": body_sha256(body),
            "bytes": len(data),
        },
        "end_marker": nonce,
        "warnings": warnings,
    }
    with request_out:
        request_out.write(data)  # type: ignore[attr-defined]
    with manifest_out:
        json.dump(manifest, manifest_out, indent=2, sort_keys=True)  # type: ignore[arg-type]
        manifest_out.write("\n")  # type: ignore[attr-defined]
    return PrepareResult(
        request_path=request_path,
        manifest_path=manifest_path,
        manifest=manifest,
        roles=roles,
        policy=policy,
        warnings=tuple(warnings),
        gate_run=gate_run,
    )


def body_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8", "surrogateescape")).hexdigest()
