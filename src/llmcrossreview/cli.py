"""Command line. Thin: parse arguments, call a service, print the result.

Exit status: 0 success; 1 a gate failed, a review was not accepted, or merge-check did not
pass; 2 refused or invalid. An accepted review exits 0 whatever its verdict: use
`merge-check` to ask whether the change may merge.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import errno
import json
from pathlib import Path
import sys

from . import (
    __version__,
    accept,
    approval,
    author,
    config_edit,
    cycle,
    gates,
    grants,
    jobs,
    mergecheck,
    presets,
    progress,
    records,
    request,
    run,
    trust,
)
from . import roles as roles_mod
from .config import ADAPTERS, CONFIG_FILE, parse_config
from .errors import LLMCrossreviewError
from .gitx import Git
from .policy import executable_digest, head_config, load_policy
from .spec import check_item_id, load_spec


def _out(text: str = "") -> None:
    print(text, flush=True)


def _err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _head(git: Git) -> str:
    return git.resolve_commit("HEAD", label="HEAD")


# -- commands -----------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    git = Git.discover()
    path = git.root / CONFIG_FILE
    text = presets.render(
        preset=args.preset,
        spec=args.spec,
        name=args.name or git.root.name,
        base=args.base,
        builder=args.builder,
        reviewer=args.reviewer,
    )
    parse_config(text)  # a preset that does not parse is a bug here, not the user's problem
    try:
        with path.open("x", encoding="utf-8") as out:
            out.write(text)
    except FileExistsError:
        raise LLMCrossreviewError(
            f"{CONFIG_FILE} already exists; it is never overwritten."
        ) from None
    _out(f"Wrote {CONFIG_FILE} (preset {args.preset}, spec {args.spec}).")
    if not git.is_ignored(".llmcrossreview/.probe"):
        _out("Add `.llmcrossreview/` to .gitignore: artifacts must not dirty the tree.")
    _out("Commit it on the policy ref (project.base) before preparing reviews from a branch.")
    return 0


def cmd_config_show(args: argparse.Namespace) -> int:
    git = Git.discover()
    if args.ref is None:
        path = git.root / CONFIG_FILE
        if not path.exists():
            raise LLMCrossreviewError(f"there is no {CONFIG_FILE} in the working tree.")
        config = parse_config(path.read_bytes(), source=str(path.name))
        where = "working tree"
    else:
        ref = args.ref
        if ref == "":
            head_config = parse_config((git.root / CONFIG_FILE).read_bytes())
            ref = head_config.base
        commit = git.resolve_commit(ref, label="--ref")
        data = git.read_at(commit, CONFIG_FILE)
        if data is None:
            raise LLMCrossreviewError(f"there is no {CONFIG_FILE} at {ref}.")
        config = parse_config(data, source=f"{CONFIG_FILE} at {ref}")
        where = f"{ref} ({commit})"
    shown = asdict(config)
    shown.pop("raw", None)
    _out(f"# {CONFIG_FILE} from {where}")
    _out(json.dumps(shown, indent=2))
    _out(f"# executable digest: {executable_digest(config)}")
    return 0


def _policy(git: Git, args: argparse.Namespace):  # noqa: ANN202
    return load_policy(git, head=_head(git), policy_from=getattr(args, "policy_from", "base"))


def cmd_trust(args: argparse.Namespace) -> int:
    git = Git.discover()
    if args.action == "revoke":
        removed = trust.revoke(git)
        _out("Trust revoked." if removed else "This repository was not trusted.")
        return 0
    policy = _policy(git, args)
    if args.action == "show":
        current = trust.state(git, policy)
        _out(trust.describe(policy))
        _out(f"Repository: {current.common_dir}")
        _out(f"Store: {current.store}")
        _out("Trusted: yes" if current.trusted else (
            "Trusted: no (never approved)" if current.entry is None
            else "Trusted: no (changed since approval)"))  # fmt: skip
        return 0
    current = trust.approve(git, policy, trust.tty_confirm)
    _out(f"Trusted {current.digest} for {current.common_dir}.")
    return 0


def _print_gate_run(run: gates.GateRun) -> None:
    for result in run.results:
        extra = f" ({result.reason})" if result.reason else ""
        flag = "  <- the policy ref would run this gate" if (
            result.status == gates.SKIPPED and result.base_would_run) else ""  # fmt: skip
        _out(f"  {result.name:<22} {result.status}{extra} {result.duration_s:.1f}s{flag}")
        if result.log and not result.ok:
            _out(f"    log: {result.log}")
    if not run.complete:
        _out("  (stopped at the first failure; the remaining gates were not run)")
    _out(f"run id: {run.run_id}" + ("" if run.clean_before and run.clean_after else
         "  (tree not clean throughout: this receipt cannot be reused)"))  # fmt: skip


def cmd_gates(args: argparse.Namespace) -> int:
    git = Git.discover()
    policy = _policy(git, args)
    if policy.label:
        _out(policy.label)
    if args.action == "list":
        if policy.config.gates_none:
            _out("No gates (gates_none = true).")
        for item in gates.plan(git, policy):
            gate = item.gate
            state = "runs" if item.runs_at_head else f"SKIPPED ({item.condition})"
            if item.skipped_but_base_runs:
                state += "  <- the policy ref would run it"
            env = json.dumps(dict(gate.env))
            _out(
                f"{gate.name}: {json.dumps(list(gate.run))}  cwd={gate.cwd or '.'}  "
                f"env={env}  timeout={gate.timeout_s}s  [{state}]"
            )
        _out("trusted" if trust.state(git, policy).trusted else "NOT trusted: `trust approve`")
        return 0
    trust.require_trusted(git, policy)
    result = gates.run(git, policy, head=_head(git), stop_first=True)
    _print_gate_run(result)
    return 0 if result.passed else 1


def cmd_author(args: argparse.Namespace) -> int:
    git = Git.discover()
    policy = _policy(git, args)
    if args.action == "init":
        from .spec import check_item_id

        item = check_item_id(args.item, policy.config.spec.id_pattern)
        where = cycle.position(records.ItemRecords(git, item))
        round_cycle = args.cycle or where.cycle
        round_number = args.round or where.round
        path = author.init(git, policy.config, item, cycle=round_cycle, round_number=round_number)
        _out(f"Wrote {path.relative_to(git.root)}. Fill every section; it is never overwritten.")
        if (round_cycle, round_number) != (where.cycle, where.round):
            _err(
                f"WARNING: the accepted reviews say the next is cycle {where.cycle} round "
                f"{where.round}; `review prepare` will refuse this file."
            )
        return 0
    parsed = author.parse(Path(args.file), policy.config)
    _out(f"{args.file}: {parsed.item} cycle {parsed.cycle} round {parsed.round}: complete "
         f"({', '.join(section for section, _ in parsed.sections)}).")  # fmt: skip
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    git = Git.discover()
    options = request.PrepareOptions(
        item=args.item,
        author_path=Path(args.author),
        diff_base=args.base,
        gate_run=args.gate_run,
        no_verify=args.no_verify,
        draft=args.draft,
        builder=args.builder,
        reviewer=args.reviewer,
        allow_same_model=args.allow_same_model,
        policy_from=args.policy_from,
        brief_path=Path(args.brief) if args.brief else None,
    )
    try:
        result = request.prepare(git, options)
    except request.GateFailure as failure:
        _print_gate_run(failure.gate_run)
        _err(f"FAIL: {failure}")
        return 1
    roles = result.roles
    if result.policy.label:
        _out(result.policy.label)
    _out(
        f"builder:  {roles.builder.adapter}  (from {roles.builder.source}; declared, not verified)"
    )
    _out(f"reviewer: {roles.reviewer.adapter}  (from {roles.reviewer.source})")
    if roles.same_model:
        _out("SAME-MODEL: builder and reviewer are the same model.")
    if result.gate_run is not None:
        _print_gate_run(result.gate_run)
    for warning in result.warnings:
        _err(f"WARNING: {warning}")
    _out(f"request:  {result.request_path.relative_to(git.root)}")
    _out(f"manifest: {result.manifest_path.relative_to(git.root)}")
    _out(f"verification: {result.manifest['verification']['summary']}")  # type: ignore[index]
    return 0


# -- roles ---------------------------------------------------------------------------------


def _show_reviewer(setup: roles_mod.ReviewerSetup) -> None:
    if setup.settings is None:
        _out(f"  model:    NOT SET: {setup.problem}")
        return
    settings = setup.settings
    _out(f"  model:    {settings.model}  (from {settings.model_source})")
    _out(f"  effort:   {settings.effort or 'default'}  (from {settings.effort_source})")
    _out(f"  timeout:  {settings.timeout_s}s  (from {settings.timeout_source})")


def cmd_roles_show(args: argparse.Namespace) -> int:
    git = Git.discover()
    policy = _policy(git, args)
    config = policy.config
    head = _head(git)
    _out(
        f"Policy: {policy.source} {policy.ref_name}"
        + (f"  [{policy.label}]" if policy.label else "")
    )
    builder = config.builder
    reviewer = config.reviewer
    if args.item:
        view = load_spec(git, config, args.item, head=head, policy_commit=policy.ref_commit)
        resolved = roles_mod.resolve(config, view, builder=None, reviewer=None,
                                     allow_same_model=True)  # fmt: skip
        _out(f"builder:  {resolved.builder.adapter}  (from {resolved.builder.source})")
        _out(f"reviewer: {resolved.reviewer.adapter}  (from {resolved.reviewer.source})")
        builder, reviewer = resolved.builder.adapter, resolved.reviewer.adapter
    else:
        _out(f"builder:  {builder or 'NOT SET'}  (from config [roles])")
        _out(f"reviewer: {reviewer or 'NOT SET'}  (from config [roles])")
    if builder is not None and builder == reviewer:
        _out(f"SAME-MODEL: {builder} would review its own work (policy: {config.same_model}).")
    if reviewer is not None:
        _show_reviewer(roles_mod.reviewer_setup(config, reviewer))
    if args.item:
        lock = cycle.position(records.ItemRecords(git, args.item)).lock
        if lock is not None and (lock.builder, lock.reviewer) != (builder, reviewer):
            _out(
                f"LOCKED: {args.item} is in a cycle locked to builder {lock.builder}, reviewer "
                f"{lock.reviewer}. To switch it, run in your terminal: llmcrossreview review "
                f"reassign {args.item} --builder {builder} --reviewer {reviewer}"
            )
    missing = False
    if args.check and builder is not None:
        for ready, line in roles_mod.check_builder(builder):
            missing |= not ready
            _out(f"  builder {'ready' if ready else 'MISSING'}:  {line}")
    if args.check and reviewer is not None:
        for line in roles_mod.check_reviewer(git, config, reviewer, head):
            _out(f"  reviewer ready:  {line}")
    _out()
    _out("Change for the project:  llmcrossreview roles set --reviewer claude|codex --model M")
    _out("For one item:            llmcrossreview review prepare ITEM --reviewer claude|codex")
    _out("For one send:            llmcrossreview review run REQUEST --model M")
    return 1 if missing else 0


def cmd_roles_set(args: argparse.Namespace) -> int:
    git = Git.discover()
    path = git.root / CONFIG_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise LLMCrossreviewError(f"there is no {CONFIG_FILE} here; run `init` first.") from None
    change = config_edit.RoleChange(args.builder, args.reviewer, args.model, args.effort)
    edited, config, changes = config_edit.apply(text, change)
    if not changes:
        _out(f"{CONFIG_FILE} already says so; nothing changed.")
        return 0
    path.write_text(edited, encoding="utf-8")
    for line in changes:
        _out(f"{CONFIG_FILE}: {line}")
    _out(
        f"Commit it. The policy is read from {config.base}, so it applies once it is there; a "
        "branch that commits it is read with `--policy-from head` (labelled)."
    )
    _out("An item already in a review cycle keeps its locked roles: `review reassign` moves it.")
    return 0


# -- review run, approval, jobs, merge-check -----------------------------------------------


def _print_job(status: jobs.JobStatus) -> None:
    verdict = f" — {status.verdict}" if status.verdict else ""
    _out(f"{status.attempt}  {status.item}  {status.state}{verdict}")
    for reason in status.reasons:
        _out(f"    - {reason}")
    if status.response:
        _out(f"    reply: {status.response}")
    if status.finished and status.state != accept.ACCEPTED:
        _out(f"    kept for inspection: {status.directory}")


def _job_exit(status: jobs.JobStatus) -> int:
    return 0 if status.state == accept.ACCEPTED else 1


def cmd_review_run(args: argparse.Namespace) -> int:
    git = Git.discover()
    options = run.RunOptions(
        request=Path(args.request),
        model=args.model,
        effort=args.effort,
        timeout_s=args.timeout,
        allow_global_instructions=args.allow_global_instructions,
        confirmed_round=args.confirmed_round,
    )
    if args.dry_run:
        planned = run.dry_run(git, options)
        for check in planned.checks:
            _out(f"preflight: {check}")
        for line in planned.round_limits:
            _out(f"round limits: {line}")
        _out()
        _out(planned.action.describe())
        _out("\nDry run: nothing was sent and nothing was spent.")
        return 0
    sent = run.send(git, options, confirm=approval.tty_confirm)
    for check in sent.plan.checks:
        _out(f"preflight: {check}")
    _out(f"approved ({sent.approved_by}); sent as job {sent.attempt}")
    if args.detach:
        _out(f"Follow it with `llmcrossreview jobs wait {sent.attempt}`.")
        return 0
    _out(f"Waiting (up to {sent.plan.settings.timeout_s}s). Ctrl-C stops waiting, not the review.")
    try:
        sent.worker.wait()
    except KeyboardInterrupt:
        _err(f"\nStill running: `llmcrossreview jobs wait {sent.attempt}`.")
        return 1
    status = jobs.find(git, sent.attempt)
    _print_job(status)
    return _job_exit(status)


def cmd_review_status(args: argparse.Namespace) -> int:
    git = Git.discover()
    item_records = records.ItemRecords(git, args.item)
    where = cycle.position(item_records)
    lock = where.lock
    _out(
        f"{args.item}: next is cycle {where.cycle} round {where.round}"
        + (f", against {where.previous_reviewed}" if where.previous_reviewed else "")
    )
    if lock is None:
        _out("roles: not locked (nothing sent yet)")
    else:
        _out(
            f"locked: builder {lock.builder}, reviewer {lock.reviewer}, contract "
            f"{lock.contract_id or '(locks at the next send)'}"
        )
    for entry in item_records.ledger():
        labels = f"  [{'; '.join(entry.labels)}]" if entry.labels else ""
        _out(
            f"  accepted: cycle {entry.cycle} round {entry.round} {entry.verdict} of "
            f"{entry.head[:12]} (job {entry.attempt}){labels}"
        )
    for status in jobs.list_jobs(git, args.item):
        _print_job(status)
    return 0


def cmd_review_reassign(args: argparse.Namespace) -> int:
    git = Git.discover()
    done = cycle.reassign(
        git, args.item, builder=args.builder, reviewer=args.reviewer, confirm=approval.tty_confirm
    )
    if done.new_cycle:
        _out(f"{args.item}: cycle {done.cycle} starts at a broad round 1.")
    else:
        _out(f"{args.item}: the lock of cycle {done.cycle} was replaced (nothing was accepted).")
    _out(f"builder {done.builder}, reviewer {done.reviewer}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    action = approval.approve(args.action_id, approval.tty_confirm)
    _out(f"Approved action {action.id} for one use. Run the command that asked for it again.")
    return 0


def cmd_grant(args: argparse.Namespace) -> int:
    if args.action == "list":
        found = grants.active()
        if not found:
            _out("No active standing grants.")
        for grant in found:
            items = "any item" if grants.ANY_ITEM in grant.items else ", ".join(grant.items)
            if grant.permanent:
                state = "permanent"
            else:
                state = "EXPIRED" if grant.expired() else f"expires {grant.expires_at}"
            cap = "\u221e" if grant.sends is None else grant.sends
            _out(
                f"{grant.id}  {grants.used(grant.id)}/{cap} sends used  {state}  "
                f"rounds {grant.check_in_after}/{grant.max_rounds}  {items}  "
                f"model {grant.terms.get('model')}, effort "
                f"{grant.terms.get('effort') or 'default'}"
            )
        return 0
    if args.action == "revoke":
        grants.revoke(args.grant_id)
        _out(f"Revoked {args.grant_id}. Sends already made are unaffected.")
        return 0
    if args.permanent:
        hours = None
    elif args.sends is None:
        raise LLMCrossreviewError("--sends is required unless the grant is --permanent.")
    else:
        hours = args.hours
    git = Git.discover()
    if args.any_item:
        items = [grants.ANY_ITEM]
    else:
        config = _config_at_head(git)
        items = [check_item_id(item, config.spec.id_pattern) for item in args.item or []]
    grant = run.new_grant(
        git,
        items=items,
        sends=args.sends,
        hours=hours,
        policy_from=args.policy_from,
        builder=args.builder,
        reviewer=args.reviewer,
        model=args.model,
        effort=args.effort,
        timeout_s=args.timeout,
        allow_global_instructions=args.allow_global_instructions,
        check_in_after=args.check_in_after,
        max_rounds=args.max_rounds,
    )
    grants.create(grant, approval.tty_confirm)
    if grant.permanent:
        _out(
            f"Granted {grant.id}: {grant.sends_text} paid reviews, permanent. It stops covering "
            "sends when a term changes (reviewer, model, Codex version, config); revoke it with "
            f"`llmcrossreview grant revoke {grant.id}`."
        )
    else:
        _out(f"Granted {grant.id}: up to {grant.sends} paid reviews until {grant.expires_at}.")
    return 0


def _config_at_head(git: Git):  # noqa: ANN202
    config = head_config(git, _head(git))
    if config is None:
        raise LLMCrossreviewError(f"{CONFIG_FILE} is not committed at HEAD.")
    return config


def _print_item(state: progress.ItemState) -> None:
    status = f" [{state.spec_status}]" if state.spec_status else ""
    _out(f"{state.id}{status}  {state.title}")
    _out(f"    {state.state}: {state.detail}")


def cmd_items(args: argparse.Namespace) -> int:
    git = Git.discover()
    states = progress.overview(git, _config_at_head(git), _head(git))
    if not states:
        _out("The spec has no items at HEAD.")
    for state in states:
        _print_item(state)
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    git = Git.discover()
    found = progress.next_item(
        git, _config_at_head(git), _head(git), skip_status=tuple(args.skip_status or ())
    )
    if found is None:
        _out("Every item in the spec is approved.")
        return 0
    if args.id_only:
        _out(found.id)
    else:
        _print_item(found)
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    git = Git.discover()
    if args.action == "list":
        found = jobs.list_jobs(git, args.item)
        if not found:
            _out("No review jobs.")
        for status in found:
            _print_job(status)
        return 0
    if args.action == "status":
        status = jobs.find(git, args.job)
    else:
        status = jobs.wait(git, args.job, timeout_s=args.timeout)
    _print_job(status)
    return _job_exit(status)


def cmd_merge_check(args: argparse.Namespace) -> int:
    git = Git.discover()
    result = mergecheck.check(git, args.item)
    if result.approved is not None:
        for label in result.approved.labels:
            _out(f"label: {label}")
    if result.passed:
        approved = result.approved
        assert approved is not None
        _out(
            f"PASS: {approved.reviewer} APPROVE (cycle {approved.cycle} round {approved.round}) "
            f"of {approved.head} covers HEAD {result.head}."
        )
        for path in result.after_approval:
            _out(f"  changed since the approval, as allowed: {path}")
        return 0
    _err(f"FAIL: {args.item} may not merge:")
    for reason in result.reasons:
        _err(f"  - {reason}")
    return 1


# -- parser -------------------------------------------------------------------------------


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _policy_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--policy-from",
        choices=("base", "head"),
        default="base",
        help="read policy from the policy ref (default) or, labelled, from HEAD",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llmcrossreview", description=__doc__)
    parser.add_argument("--version", action="version", version=f"llmcrossreview {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write a starting .llmcrossreview.toml")
    init.add_argument("--preset", choices=sorted(presets.GATES), default="blank")
    init.add_argument("--spec", choices=("csv", "brief"), default="brief")
    init.add_argument("--name")
    init.add_argument("--base", default="origin/main")
    init.add_argument("--builder", choices=ADAPTERS, default="claude")
    init.add_argument("--reviewer", choices=ADAPTERS, default="codex")
    init.set_defaults(func=cmd_init)

    config = sub.add_parser("config", help="show configuration")
    config_sub = config.add_subparsers(dest="action", required=True)
    show = config_sub.add_parser("show")
    show.add_argument("--ref", nargs="?", const="", default=None,
                      help="read at a ref (default with no value: project.base)")  # fmt: skip
    show.set_defaults(func=cmd_config_show)

    trust_parser = sub.add_parser("trust", help="show, approve or revoke the executable config")
    trust_parser.add_argument("action", choices=("show", "approve", "revoke"))
    _policy_flag(trust_parser)
    trust_parser.set_defaults(func=cmd_trust)

    gates_parser = sub.add_parser("gates", help="list or run gates")
    gates_parser.add_argument("action", choices=("list", "run"))
    _policy_flag(gates_parser)
    gates_parser.set_defaults(func=cmd_gates)

    author_parser = sub.add_parser("author", help="create or check an author file")
    author_sub = author_parser.add_subparsers(dest="action", required=True)
    a_init = author_sub.add_parser("init")
    a_init.add_argument("item")
    a_init.add_argument("--round", type=_positive, help="default: from the accepted reviews")
    a_init.add_argument("--cycle", type=_positive, help="default: from the accepted reviews")
    _policy_flag(a_init)
    a_init.set_defaults(func=cmd_author)
    a_check = author_sub.add_parser("check")
    a_check.add_argument("file")
    _policy_flag(a_check)
    a_check.set_defaults(func=cmd_author)

    review = sub.add_parser("review", help="prepare, run and track reviews")
    review_sub = review.add_subparsers(dest="action", required=True)
    prep = review_sub.add_parser("prepare")
    prep.add_argument("item")
    prep.add_argument("--author", required=True, metavar="FILE")
    prep.add_argument("--base", metavar="REV", help="diff base (default: project.base)")
    prep.add_argument("--gate-run", metavar="ID")
    mode = prep.add_mutually_exclusive_group()
    mode.add_argument("--no-verify", action="store_true")
    mode.add_argument("--draft", action="store_true")
    prep.add_argument("--builder", choices=ADAPTERS)
    prep.add_argument("--reviewer", choices=ADAPTERS)
    prep.add_argument("--allow-same-model", action="store_true")
    prep.add_argument("--brief", metavar="PATH", help="brief file (brief provider only)")
    _policy_flag(prep)
    prep.set_defaults(func=cmd_prepare)

    run_parser = review_sub.add_parser("run", help="send a prepared request (PAID; approval)")
    run_parser.add_argument("request", help="the *.request.md that prepare wrote")
    run_parser.add_argument("--dry-run", action="store_true", help="every free check; no send")
    run_parser.add_argument("--detach", action="store_true", help="return once it is sent")
    run_parser.add_argument("--model")
    run_parser.add_argument("--effort")
    run_parser.add_argument("--timeout", type=_positive, metavar="SECONDS")
    run_parser.add_argument(
        "--allow-global-instructions",
        action="store_true",
        help="send although $CODEX_HOME/AGENTS.md reaches the reviewer (labelled)",
    )
    run_parser.add_argument(
        "--confirmed-round",
        type=_positive,
        metavar="N",
        help="the user confirmed round N in chat (a standing grant past its check-in or cap)",
    )
    run_parser.set_defaults(func=cmd_review_run)

    status_parser = review_sub.add_parser("status", help="rounds, locks and jobs of an item")
    status_parser.add_argument("item")
    status_parser.set_defaults(func=cmd_review_status)

    reassign = review_sub.add_parser("reassign", help="change locked roles (approval)")
    reassign.add_argument("item")
    reassign.add_argument("--builder", choices=ADAPTERS, required=True)
    reassign.add_argument("--reviewer", choices=ADAPTERS, required=True)
    reassign.set_defaults(func=cmd_review_reassign)

    roles_parser = sub.add_parser(
        "roles", help="who builds, who reviews and with which model; `roles set` changes them"
    )
    roles_parser.add_argument(
        "--check", action="store_true", help="run the reviewer's free checks (Claude: preflight)"
    )
    _policy_flag(roles_parser)
    roles_parser.set_defaults(func=cmd_roles_show, item=None)
    roles_sub = roles_parser.add_subparsers(dest="action")
    r_show = roles_sub.add_parser("show", help="(the default) the roles and reviewer settings")
    r_show.add_argument("item", nargs="?", help="also the item's own declaration and lock")
    r_show.add_argument(
        "--check", action="store_true", help="run the reviewer's free checks (Claude: preflight)"
    )
    _policy_flag(r_show)
    r_show.set_defaults(func=cmd_roles_show)
    r_set = roles_sub.add_parser("set", help=f"change them in {CONFIG_FILE}")
    r_set.add_argument("--builder", choices=ADAPTERS)
    r_set.add_argument("--reviewer", choices=ADAPTERS)
    r_set.add_argument("--model", help="the reviewer's model, e.g. opus or gpt-6.2-sol")
    r_set.add_argument("--effort", help="the reviewer's effort, e.g. high")
    r_set.set_defaults(func=cmd_roles_set)

    approve = sub.add_parser("approve", help="approve one pending action, at your terminal")
    approve.add_argument("action_id")
    approve.set_defaults(func=cmd_approve)

    grant_parser = sub.add_parser(
        "grant", help="approve several paid reviews ahead of time (standing grants)"
    )
    grant_sub = grant_parser.add_subparsers(dest="action", required=True)
    g_create = grant_sub.add_parser("create", help="at your terminal")
    which = g_create.add_mutually_exclusive_group(required=True)
    which.add_argument("--item", action="append", metavar="ID", help="repeat for each item")
    which.add_argument("--any-item", action="store_true")
    g_create.add_argument(
        "--sends", type=_positive, help="most paid reviews (optional with --permanent: unlimited)"
    )
    lifetime = g_create.add_mutually_exclusive_group(required=True)
    lifetime.add_argument("--hours", type=_positive, help="until it expires")
    lifetime.add_argument(
        "--permanent", action="store_true", help="never expires; revoke with `grant revoke`"
    )
    g_create.add_argument("--builder", choices=ADAPTERS)
    g_create.add_argument("--reviewer", choices=ADAPTERS)
    g_create.add_argument("--model")
    g_create.add_argument("--effort")
    g_create.add_argument("--timeout", type=_positive, metavar="SECONDS")
    g_create.add_argument("--allow-global-instructions", action="store_true")
    g_create.add_argument(
        "--check-in-after",
        type=_positive,
        default=grants.DEFAULT_CHECK_IN_AFTER,
        metavar="N",
        help=f"later rounds need a chat confirmation (default {grants.DEFAULT_CHECK_IN_AFTER})",
    )
    g_create.add_argument(
        "--max-rounds",
        type=_positive,
        default=grants.DEFAULT_MAX_ROUNDS,
        metavar="N",
        help="past it, each round needs its own chat confirmation "
        f"(default {grants.DEFAULT_MAX_ROUNDS}; at most {grants.MAX_ROUNDS})",
    )
    _policy_flag(g_create)
    g_list = grant_sub.add_parser("list")
    g_revoke = grant_sub.add_parser("revoke")
    g_revoke.add_argument("grant_id")
    for one in (g_create, g_list, g_revoke):
        one.set_defaults(func=cmd_grant)

    items_parser = sub.add_parser("items", help="where every item of the spec stands")
    items_parser.set_defaults(func=cmd_items)
    next_parser = sub.add_parser("next", help="the first item that is not approved")
    next_parser.add_argument("--id-only", action="store_true")
    next_parser.add_argument(
        "--skip-status", action="append", metavar="VALUE", help="CSV status to skip; repeatable"
    )
    next_parser.set_defaults(func=cmd_next)

    jobs_parser = sub.add_parser("jobs", help="review jobs")
    jobs_sub = jobs_parser.add_subparsers(dest="action", required=True)
    jobs_list = jobs_sub.add_parser("list")
    jobs_list.add_argument("--item")
    jobs_list.set_defaults(func=cmd_jobs)
    for name in ("status", "wait"):
        one = jobs_sub.add_parser(name)
        one.add_argument("job")
        if name == "wait":
            one.add_argument("--timeout", type=_positive, metavar="SECONDS")
        one.set_defaults(func=cmd_jobs)

    merge = sub.add_parser("merge-check", help="does an accepted APPROVE cover HEAD?")
    merge.add_argument("item")
    merge.set_defaults(func=cmd_merge_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except LLMCrossreviewError as exc:
        _err(f"FAIL: {exc}")
        return 2
    except PermissionError as exc:  # EACCES and EPERM: a sandbox refused a write or a socket
        _err(f"FAIL: {_refused(exc)}")
        return 2
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise
        _err(f"FAIL: {_refused(exc)}")
        return 2


def _refused(exc: OSError) -> str:
    what = f"{exc.strerror}: {exc.filename}" if exc.filename else exc.strerror
    return (
        f"the system refused this ({what}). If this runs in a builder's sandbox: `review run` "
        "writes the records under .git and the approval state, and its reviewer needs the "
        "network. For a Codex builder, add the allow rule that `llmcrossreview roles --check` "
        "prints when you run it in your own terminal. The rest of the loop works sandboxed."
    )


if __name__ == "__main__":
    sys.exit(main())
