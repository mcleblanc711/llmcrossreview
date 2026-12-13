"""`review run`: check a prepared request, get approval, send it once to the reviewer.

Every pin comes from the manifest; the Markdown is never searched and the request is never
regenerated. Everything that can be checked is checked for free before approval is asked for,
and checked again after it, because the wait at the prompt can be long. A change in between
refuses the send.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from . import __version__, approval, contracts, grants, jobs
from . import cycle as cycle_mod
from . import gates as gates_mod
from .config import Config
from .errors import LLMCrossreviewError
from .gitx import Git
from .policy import Policy, load_pinned, load_policy
from .records import INSUFFICIENT, FileLock, ItemRecords, dump_json, now, write_new
from .request import END_MARKER_PREFIX
from .reviewers import claude, codex
from .reviewers.base import Settings

REQUEST_SUFFIX = ".request.md"
DRAFT_SUFFIX = ".request.draft.md"
FULL_HASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
HEX = re.compile(r"[0-9a-f]{16,64}")
VERIFICATION_STATES = ("gates-passed", "gates-none", "not-verified", "draft")
REVIEWERS = (codex.NAME, claude.NAME)
DIRTY_SHOWN = 10


@dataclass(frozen=True)
class RunOptions:
    request: Path
    model: str | None = None
    effort: str | None = None
    timeout_s: int | None = None
    allow_global_instructions: bool = False
    # The round the user confirmed in chat, for a standing grant past its check-in or cap.
    confirmed_round: int | None = None


@dataclass(frozen=True)
class Pins:
    """What a manifest pins, type-checked. Anything missing or odd refuses."""

    item: str
    cycle: int
    round: int
    head: str
    diff_base: str
    previous_reviewed: str | None
    builder: str
    reviewer: str
    same_model: bool
    contract_id: str
    contract_digest: str
    nonce: str
    request_path: str
    request_sha256: str
    request_bytes: int
    policy_source: str
    policy_ref: str
    policy_commit: str
    policy_digest: str
    policy_label: str | None
    verification_state: str


@dataclass(frozen=True)
class RunPlan:
    pins: Pins
    policy: Policy
    request: bytes
    manifest: bytes
    manifest_path: Path
    request_file: Path
    settings: Settings
    reviewer_version: str
    profile: codex.Profile | None  # Codex: the sandbox profile
    reviewer_binary: str | None  # Claude: the versioned binary the preflight ran
    checks: tuple[str, ...]
    labels: tuple[str, ...]
    global_instructions: tuple[tuple[str, str], ...]
    action: approval.Action
    terms: dict[str, Any]  # what a standing grant must match
    round_limits: tuple[str, ...] = ()  # what each standing grant says about this round


@dataclass(frozen=True)
class Sent:
    plan: RunPlan
    attempt: str
    directory: Path
    approved_by: str
    worker: subprocess.Popen[bytes]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _field(table: Mapping[str, Any], dotted: str, kind: type, *, optional: bool = False) -> Any:
    value: Any = table
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    if value is None and optional:
        return None
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise LLMCrossreviewError(f"the manifest's {dotted!r} is missing or not {kind.__name__}.")
    return value


def read_pins(manifest: Mapping[str, Any], *, require_this_tool: bool = True) -> Pins:
    if manifest.get("schema") != 1:
        raise LLMCrossreviewError("the manifest schema is not one this version reads.")
    if manifest.get("draft") is not False:
        raise LLMCrossreviewError("this is a draft request; `run` never sends a draft.")
    tool = _field(manifest, "tool_version", str)
    if require_this_tool and tool != __version__:
        raise LLMCrossreviewError(
            f"the request was prepared by llmcrossreview {tool}; this is {__version__}. "
            "Prepare it again."
        )
    pins = Pins(
        item=_field(manifest, "item", str),
        cycle=_field(manifest, "cycle", int),
        round=_field(manifest, "round", int),
        head=_field(manifest, "head", str),
        diff_base=_field(manifest, "diff_base.commit", str),
        previous_reviewed=_field(manifest, "previous_reviewed", str, optional=True),
        builder=_field(manifest, "roles.builder.adapter", str),
        reviewer=_field(manifest, "roles.reviewer.adapter", str),
        same_model=_field(manifest, "roles.same_model", bool),
        contract_id=_field(manifest, "contract.id", str),
        contract_digest=_field(manifest, "contract.digest", str),
        nonce=_field(manifest, "end_marker", str),
        request_path=_field(manifest, "request.path", str),
        request_sha256=_field(manifest, "request.sha256", str),
        request_bytes=_field(manifest, "request.bytes", int),
        policy_source=_field(manifest, "policy.source", str),
        policy_ref=_field(manifest, "policy.ref", str),
        policy_commit=_field(manifest, "policy.commit", str),
        policy_digest=_field(manifest, "policy.digest", str),
        policy_label=_field(manifest, "policy.label", str, optional=True),
        verification_state=_field(manifest, "verification.state", str),
    )
    for name in ("head", "diff_base", "policy_commit", "previous_reviewed"):
        value = getattr(pins, name)
        if value is not None and not FULL_HASH.fullmatch(value):
            raise LLMCrossreviewError(f"the manifest's {name} is not a full commit hash.")
    if not HEX.fullmatch(pins.nonce):
        raise LLMCrossreviewError("the manifest's end marker is malformed.")
    if pins.verification_state not in VERIFICATION_STATES or pins.verification_state == "draft":
        raise LLMCrossreviewError(
            f"the manifest's verification state is {pins.verification_state!r}."
        )
    return pins


def _read(path: Path, what: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise LLMCrossreviewError(f"cannot read the {what} {path}: {exc.strerror}.") from None


def locate(request: Path) -> tuple[Path, Path]:
    """The request file and the manifest beside it."""
    name = request.name
    if name.endswith(DRAFT_SUFFIX):
        raise LLMCrossreviewError("this is a draft request; `run` never sends a draft.")
    if not name.endswith(REQUEST_SUFFIX):
        raise LLMCrossreviewError(f"{name} is not a request file (*{REQUEST_SUFFIX}).")
    return request, request.with_name(name[: -len(REQUEST_SUFFIX)] + ".manifest.json")


def require_unchanged(git: Git, head: str) -> None:
    """HEAD and the tree must be what the request describes."""
    current = git.resolve_commit("HEAD", label="HEAD")
    if current != head:
        raise LLMCrossreviewError(
            f"HEAD is {current[:12]}, but the request reviews {head[:12]}. Prepare a new "
            "request; nothing was sent."
        )
    dirty = git.dirty_paths()
    if dirty:
        shown = "\n".join(f"  {entry}" for entry in dirty[:DIRTY_SHOWN])
        raise LLMCrossreviewError(
            "the working tree is not clean, so the reviewer would see code that is not in the "
            f"request; nothing was sent:\n{shown}"
        )


@dataclass(frozen=True)
class Ready:
    """What one reviewer's free checks established, and what a send would use."""

    reviewer: str
    settings: Settings
    version: str
    checks: tuple[str, ...]
    profile: codex.Profile | None = None
    binary: str | None = None
    global_instructions: tuple[tuple[str, str], ...] = ()
    readable_ignored: tuple[str, ...] = ()


def _codex_ready(git: Git, options: RunOptions, config: Config, pins: Pins) -> Ready:
    # Before any codex command runs in the repository.
    codex.require_no_project_config(git.root)
    version = codex.require_verified_version()
    home = codex.codex_home()
    instructions = codex.global_instructions(home)
    if instructions and not options.allow_global_instructions:
        raise LLMCrossreviewError(
            f"{instructions[0][0]} would reach the reviewer, and no Codex setting keeps it "
            "out. Move it aside, or pass --allow-global-instructions to send it, labelled."
        )
    settings = codex.resolve_settings(
        config.codex, home, model=options.model, effort=options.effort, timeout_s=options.timeout_s
    )
    profile = codex.build_profile(git, config.codex.readable_ignored, config.artifacts_dir)
    checks = codex.preflight(git, profile, head=pins.head, artifacts_dir=config.artifacts_dir)
    return Ready(
        codex.NAME,
        settings,
        version,
        checks,
        profile=profile,
        global_instructions=instructions,
        readable_ignored=config.codex.readable_ignored,
    )


def _claude_ready(
    git: Git,
    config: Config,
    head: str,
    *,
    model: str | None,
    effort: str | None,
    timeout_s: int | None,
    request_bytes: int | None,
) -> Ready:
    """Resolve the settings, then prove the exact command line in the free preflight."""
    settings = claude.resolve_settings(
        config.claude, claude.config_dir(), model=model, effort=effort, timeout_s=timeout_s
    )
    found = claude.preflight(git, settings, head=head, artifacts_dir=config.artifacts_dir)
    window = found.context_window
    estimate = int((request_bytes or 0) * claude.TOKENS_PER_BYTE)
    if window is not None and estimate > window * claude.MAX_CONTEXT_SHARE:
        raise LLMCrossreviewError(
            f"the request is about {estimate:,} tokens; {found.settings.model} has a "
            f"{window:,}-token context, which leaves too little room to read the code. Split "
            "the change, or pick a model with a larger context."
        )
    return Ready(claude.NAME, found.settings, found.version, found.checks, binary=found.binary)


def _terms(
    git: Git,
    builder: str,
    reviewer: str,
    contract_id: str,
    contract_digest: str,
    policy: Policy,
    ready: Ready,
) -> dict[str, Any]:
    """Codex sends bind its CLI version. Claude sends prove the installed CLI before each one
    (its preflight), and Claude Code updates itself often, so its version is recorded, not
    bound."""
    return grants.terms(
        clone=str(git.common_dir()),
        builder=builder,
        reviewer=reviewer,
        contract_id=contract_id,
        contract_digest=contract_digest,
        policy=policy,
        model=ready.settings.model,
        effort=ready.settings.effort,
        timeout_s=ready.settings.timeout_s,
        codex_version=ready.version if reviewer == codex.NAME else None,
        readable_ignored=ready.readable_ignored,
        global_instructions=ready.global_instructions,
    )


def _check_request(data: bytes, pins: Pins) -> None:
    """The request is exactly what prepare wrote, and something the reviewer can receive."""
    if _sha256(data) != pins.request_sha256 or len(data) != pins.request_bytes:
        raise LLMCrossreviewError(
            "the request file does not match its manifest (it changed after prepare); "
            "nothing was sent."
        )
    if not data.endswith(f"\n{END_MARKER_PREFIX}{pins.nonce}\n".encode()):
        raise LLMCrossreviewError("the request does not end with the manifest's end marker.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LLMCrossreviewError(
            f"the request is not valid UTF-8 (byte {exc.start}), usually a diff of a file in "
            "another encoding. The reviewer can't receive it byte for byte, so it is not sent."
        ) from None
    if pins.reviewer == codex.NAME and len(text) > codex.MAX_INPUT_CHARS:
        raise LLMCrossreviewError(
            f"the request is {len(text):,} characters; Codex accepts at most "
            f"{codex.MAX_INPUT_CHARS:,}. It is never truncated: split the change."
        )


def _check_round(records: ItemRecords, pins: Pins) -> cycle_mod.Position:
    where = cycle_mod.position(records)
    if (pins.cycle, pins.round) != (where.cycle, where.round):
        decided = [
            entry
            for entry in records.ledger()
            if (entry.cycle, entry.round) == (pins.cycle, pins.round)
            and entry.verdict != INSUFFICIENT
        ]
        if decided:
            raise LLMCrossreviewError(
                f"cycle {pins.cycle} round {pins.round} of {pins.item} already has an accepted "
                f"verdict ({decided[-1].verdict}, attempt {decided[-1].attempt}); nothing was "
                "sent."
            )
        raise LLMCrossreviewError(
            f"the request is cycle {pins.cycle} round {pins.round}, but the accepted reviews "
            f"say the next is cycle {where.cycle} round {where.round}. Prepare a new request."
        )
    if pins.previous_reviewed != where.previous_reviewed:
        raise LLMCrossreviewError(
            "the request was prepared against a different previous review than the records "
            "now hold. Prepare a new request."
        )
    cycle_mod.check_lock(
        where.lock,
        item=pins.item,
        builder=pins.builder,
        reviewer=pins.reviewer,
        contract_id=pins.contract_id,
        contract_digest=pins.contract_digest,
    )
    return where


def plan(git: Git, options: RunOptions) -> RunPlan:
    """Every free check, ending with the sandbox preflight. Sends nothing."""
    request_file, manifest_path = locate(options.request.resolve())
    manifest_bytes = _read(manifest_path, "manifest")
    pins = read_pins(_parse_manifest(manifest_bytes, manifest_path))
    if options.confirmed_round is not None and options.confirmed_round != pins.round:
        raise LLMCrossreviewError(
            f"--confirmed-round {options.confirmed_round} does not match this request, which is "
            f"cycle {pins.cycle} round {pins.round}; nothing was sent."
        )

    contract = contracts.load(pins.contract_id)
    if contract.digest != pins.contract_digest:
        raise LLMCrossreviewError(
            f"the installed {pins.contract_id} is not the one the request was written with."
        )
    if (git.root / pins.request_path).resolve() != request_file:
        raise LLMCrossreviewError(
            f"the manifest describes {pins.request_path}, not {request_file}."
        )
    data = _read(request_file, "request")
    _check_request(data, pins)
    require_unchanged(git, pins.head)

    policy = load_pinned(
        git,
        source=pins.policy_source,
        ref_name=pins.policy_ref,
        ref_commit=pins.policy_commit,
        head=pins.head,
        digest=pins.policy_digest,
        label=pins.policy_label,
    )
    config = policy.config
    if config.contract != pins.contract_id:
        raise LLMCrossreviewError("the pinned policy names another contract than the manifest.")
    gates_mod.artifacts_root(git, config)

    if pins.reviewer not in REVIEWERS:
        raise LLMCrossreviewError(f"the manifest names an unknown reviewer {pins.reviewer!r}.")
    if pins.same_model != (pins.builder == pins.reviewer):
        raise LLMCrossreviewError("the manifest's roles contradict its same-model flag.")
    if pins.same_model and config.same_model != "allow-labelled":
        raise LLMCrossreviewError("the pinned policy refuses a same-model review.")

    _check_round(ItemRecords(git, pins.item), pins)

    if pins.reviewer == codex.NAME:
        ready = _codex_ready(git, options, config, pins)
    else:
        ready = _claude_ready(
            git,
            config,
            pins.head,
            model=options.model,
            effort=options.effort,
            timeout_s=options.timeout_s,
            request_bytes=len(data),
        )
    # The preflight ran beside the tree: it must have left nothing behind.
    require_unchanged(git, pins.head)
    settings, instructions = ready.settings, ready.global_instructions

    labels = []
    if pins.same_model:
        labels.append("SAME-MODEL")
    if pins.verification_state == "not-verified":
        labels.append("NOT VERIFIED")
    if policy.label:
        labels.append(policy.label)
    if instructions:
        labels.append("GLOBAL-INSTRUCTIONS")

    reviewer_inputs: dict[str, Any] = (
        {
            "codex_version": ready.version,
            "readable_ignored": list(config.codex.readable_ignored),
            "global_instructions": [f"{path} sha256 {digest}" for path, digest in instructions],
        }
        if pins.reviewer == codex.NAME
        else {"claude_cli": f"{ready.version} at {ready.binary}"}
    )
    action = approval.Action(
        "review-run",
        {
            "clone": str(git.common_dir()),
            "item": pins.item,
            "cycle": pins.cycle,
            "round": pins.round,
            "request": pins.request_path,
            "request_sha256": pins.request_sha256,
            "request_bytes": pins.request_bytes,
            "manifest_sha256": _sha256(manifest_bytes),
            "head": pins.head,
            "diff_base": pins.diff_base,
            "previous_reviewed": pins.previous_reviewed,
            "builder": pins.builder,
            "reviewer": pins.reviewer,
            "contract": f"{pins.contract_id} {pins.contract_digest}",
            "verification": pins.verification_state,
            "model": f"{settings.model} (from {settings.model_source})",
            "effort": f"{settings.effort or 'default'} (from {settings.effort_source})",
            "timeout_s": settings.timeout_s,
            **reviewer_inputs,
            "labels": labels,
        },
    )
    terms = _terms(git, pins.builder, pins.reviewer, pins.contract_id, pins.contract_digest,
                   policy, ready)  # fmt: skip
    return RunPlan(
        pins=pins,
        policy=policy,
        request=data,
        manifest=manifest_bytes,
        manifest_path=manifest_path,
        request_file=request_file,
        settings=settings,
        reviewer_version=ready.version,
        profile=ready.profile,
        reviewer_binary=ready.binary,
        checks=ready.checks,
        labels=tuple(labels),
        global_instructions=instructions,
        action=action,
        terms=terms,
        round_limits=tuple(
            grants.round_report(pins.round, options.confirmed_round, str(git.common_dir()))
        ),
    )


def dry_run(git: Git, options: RunOptions) -> RunPlan:
    """The same checks as ``send``. Spends nothing and changes no review state."""
    _request, manifest_path = locate(options.request.resolve())
    item = read_pins(_parse_manifest(_read(manifest_path, "manifest"), manifest_path)).item
    with ItemRecords(git, item).lock():
        return plan(git, options)


def send(git: Git, options: RunOptions, *, confirm: approval.Confirm) -> Sent:
    """Check, get approval, check again, and start the detached paid review."""
    _request, manifest_path = locate(options.request.resolve())
    item = read_pins(_parse_manifest(_read(manifest_path, "manifest"), manifest_path)).item
    records = ItemRecords(git, item)
    with records.lock() as item_lock:
        shown = plan(git, options)
        approved_by = approval.require(
            shown.action,
            confirm,
            standing=lambda: grants.use(
                item=shown.pins.item,
                action_id=shown.action.id,
                send_terms=shown.terms,
                verification=shown.pins.verification_state,
                same_model=shown.pins.same_model,
                round_=shown.pins.round,
                confirmed_round=options.confirmed_round,
            ),
        )
        # Everything again, with a fresh snapshot of what must be denied.
        ready = plan(git, options)
        if ready.action.id != shown.action.id:
            raise LLMCrossreviewError(
                "the inputs changed while waiting for approval, so the approval does not "
                "cover them; nothing was sent. Run it again."
            )
        return _start(git, ready, records, item_lock, approved_by)


def new_grant(
    git: Git,
    *,
    items: list[str],
    sends: int | None,
    hours: int | None,
    policy_from: str = "base",
    builder: str | None = None,
    reviewer: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_s: int | None = None,
    allow_global_instructions: bool = False,
    check_in_after: int = grants.DEFAULT_CHECK_IN_AFTER,
    max_rounds: int = grants.DEFAULT_MAX_ROUNDS,
) -> grants.Grant:
    """A standing grant on the terms a send from this clone would have now. Stores nothing."""
    head = git.resolve_commit("HEAD", label="HEAD")
    policy = load_policy(git, head=head, policy_from=policy_from)
    config = policy.config
    builder = builder or config.builder
    reviewer = reviewer or config.reviewer
    if builder is None or reviewer is None:
        raise LLMCrossreviewError("set both roles: [roles] in the config, or --builder/--reviewer.")
    if builder == reviewer:
        raise LLMCrossreviewError("a standing grant never covers a same-model review.")
    contract = contracts.load(config.contract)
    if reviewer == claude.NAME:
        ready = _claude_ready(
            git, config, head, model=model, effort=effort, timeout_s=timeout_s, request_bytes=None
        )
        terms = _terms(git, builder, reviewer, contract.id, contract.digest, policy, ready)
        return grants.build(
            items=items,
            sends=sends,
            hours=hours,
            terms_=terms,
            check_in_after=check_in_after,
            max_rounds=max_rounds,
        )
    home = codex.codex_home()
    instructions = codex.global_instructions(home)
    if instructions and not allow_global_instructions:
        raise LLMCrossreviewError(
            f"{instructions[0][0]} would reach the reviewer. Move it aside, or pass "
            "--allow-global-instructions to grant sends that carry it, labelled."
        )
    settings = codex.resolve_settings(
        config.codex, home, model=model, effort=effort, timeout_s=timeout_s
    )
    terms = grants.terms(
        clone=str(git.common_dir()),
        builder=builder,
        reviewer=reviewer,
        contract_id=contract.id,
        contract_digest=contract.digest,
        policy=policy,
        model=settings.model,
        effort=settings.effort,
        timeout_s=settings.timeout_s,
        codex_version=codex.require_verified_version(),
        readable_ignored=config.codex.readable_ignored,
        global_instructions=instructions,
    )
    return grants.build(
        items=items,
        sends=sends,
        hours=hours,
        terms_=terms,
        check_in_after=check_in_after,
        max_rounds=max_rounds,
    )


def _parse_manifest(data: bytes, path: Path) -> dict[str, Any]:
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMCrossreviewError(f"the manifest {path.name} is not JSON ({exc}).") from None
    if not isinstance(manifest, dict):
        raise LLMCrossreviewError(f"the manifest {path.name} is not a JSON object.")
    return manifest


def _start(
    git: Git, ready: RunPlan, records: ItemRecords, item_lock: FileLock, approved_by: str
) -> Sent:
    pins, config = ready.pins, ready.policy.config
    where = cycle_mod.position(records)
    directory = records.new_attempt()
    write_new(directory / "request.md", ready.request)
    write_new(directory / "manifest.json", ready.manifest)
    if ready.profile is not None:
        write_new(
            directory / "sandbox.json",
            dump_json(
                {
                    "denied": list(ready.profile.denied),
                    "readable_ignored": list(ready.profile.readable_ignored),
                    "preflight": list(ready.checks),
                }
            ),
        )
    # Roles and contract lock when the first paid review of the cycle is sent.
    if where.lock is None or where.lock.contract_digest is None:
        records.append_cycle_event(
            {
                "event": "send",
                "cycle": pins.cycle,
                "builder": pins.builder,
                "reviewer": pins.reviewer,
                "contract_id": pins.contract_id,
                "contract_digest": pins.contract_digest,
                "attempt": directory.name,
                "at": now(),
            }
        )
    manifest_sha = _sha256(ready.manifest)
    shared = {
        "cycle": pins.cycle,
        "round": pins.round,
        "head": pins.head,
        "diff_base": pins.diff_base,
        "previous_reviewed": pins.previous_reviewed,
        "builder": pins.builder,
        "reviewer": pins.reviewer,
        "same_model": pins.same_model,
        "contract_id": pins.contract_id,
        "contract_digest": pins.contract_digest,
        "verification_state": pins.verification_state,
        "draft": False,
        "labels": list(ready.labels),
        "request_sha256": pins.request_sha256,
        "manifest_sha256": manifest_sha,
    }
    receipt = {
        **shared,
        "item": pins.item,
        "tool_version": __version__,
        "approval": {"by": approved_by, "action": ready.action.id},
        "policy": {
            "source": pins.policy_source,
            "commit": pins.policy_commit,
            "digest": pins.policy_digest,
        },
        "reviewer_settings": asdict(ready.settings),
        f"{pins.reviewer}_version": ready.reviewer_version,
        "global_instructions": [list(pair) for pair in ready.global_instructions],
        "preflight": list(ready.checks),
        "sent_at": now(),
    }
    if ready.profile is not None:
        argv = codex.exec_command(
            ready.profile, ready.settings, root=git.root, output=directory / "candidate.md"
        )
        receipt |= {
            "developer_instructions": codex.DEVELOPER_INSTRUCTIONS,
            "reviewer_could_read": [
                "every tracked file",
                "the git directory: history, other branches, and .git/config",
                "system programs and libraries, and the Codex install",
                *(f"ignored path {path}" for path in ready.profile.readable_ignored),
            ],
            "denied_paths": len(ready.profile.denied),
        }
    else:
        assert ready.reviewer_binary is not None
        argv = claude.command(ready.reviewer_binary, ready.settings)
        receipt |= {
            "developer_instructions": claude.DEVELOPER_INSTRUCTIONS,
            "reviewer_could_read": [
                "a snapshot of the files tracked at the reviewed commit, without secret names "
                "(no git history, no ignored or untracked file); see snapshot.json",
            ],
        }
    job = {
        "root": str(git.root),
        "item": pins.item,
        "reviewer": pins.reviewer,
        "argv": argv,
        "model": ready.settings.model,
        "timeout_s": ready.settings.timeout_s,
        "head": pins.head,
        "nonce": pins.nonce,
        "request_path": str(ready.request_file),
        "request_sha256": pins.request_sha256,
        "manifest_path": str(ready.manifest_path),
        "manifest_sha256": manifest_sha,
        "artifacts_dir": config.artifacts_dir,
        "stem": ready.request_file.name[: -len(REQUEST_SUFFIX)],
        "receipt": receipt,
        "ledger": shared,
    }
    try:
        worker = jobs.spawn(directory, job, item_lock)
    except OSError as exc:
        jobs.write_status(directory, "failed", reasons=[f"the worker did not start: {exc}"])
        raise LLMCrossreviewError(f"the review worker did not start ({exc}).") from None
    return Sent(ready, directory.name, directory, approved_by, worker)
