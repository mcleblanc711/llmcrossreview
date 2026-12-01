"""Command line. Thin: parse arguments, call a service, print the result.

Exit status: 0 success, 1 a gate failed, 2 refused or invalid.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from . import __version__, author, gates, presets, request, trust
from .config import ADAPTERS, CONFIG_FILE, parse_config
from .errors import LLMCrossreviewError
from .gitx import Git
from .policy import executable_digest, load_policy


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
        path = author.init(git, policy.config, item, cycle=args.cycle, round_number=args.round)
        _out(f"Wrote {path.relative_to(git.root)}. Fill every section; it is never overwritten.")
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
        previous_reviewed=args.previous_reviewed,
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
    a_init.add_argument("--round", type=_positive, required=True)
    a_init.add_argument("--cycle", type=_positive, default=1)
    _policy_flag(a_init)
    a_init.set_defaults(func=cmd_author)
    a_check = author_sub.add_parser("check")
    a_check.add_argument("file")
    _policy_flag(a_check)
    a_check.set_defaults(func=cmd_author)

    review = sub.add_parser("review", help="prepare a review request")
    review_sub = review.add_subparsers(dest="action", required=True)
    prep = review_sub.add_parser("prepare")
    prep.add_argument("item")
    prep.add_argument("--author", required=True, metavar="FILE")
    prep.add_argument("--base", metavar="REV", help="diff base (default: project.base)")
    prep.add_argument("--previous-reviewed", metavar="COMMIT")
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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except LLMCrossreviewError as exc:
        _err(f"FAIL: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
