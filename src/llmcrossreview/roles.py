"""Builder and reviewer roles: which adapter plays each, and where that came from.

Precedence: run flags, then the item's declaration, then ``[roles]`` in the policy. A role that
no source sets is refused. So is a branch that changed its own item's declared roles relative
to the policy ref, unless a flag settles it. Builder identity is declared, not verified.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import ADAPTERS, Config
from .errors import LLMCrossreviewError
from .gitx import Git
from .reviewers.base import Settings
from .spec import SpecView

DISPLAY_NAMES = {"claude": "Claude", "codex": "Codex"}


@dataclass(frozen=True)
class Role:
    adapter: str
    source: str

    @property
    def name(self) -> str:
        return DISPLAY_NAMES[self.adapter]


@dataclass(frozen=True)
class Roles:
    builder: Role
    reviewer: Role

    @property
    def same_model(self) -> bool:
        return self.builder.adapter == self.reviewer.adapter

    @property
    def pair(self) -> str:
        return f"{self.builder.adapter}-{self.reviewer.adapter}"


def _pick(
    role: str,
    flag: str | None,
    spec: SpecView,
    configured: str | None,
) -> Role:
    if flag is not None:
        if flag not in ADAPTERS:
            raise LLMCrossreviewError(f"--{role} must be one of {', '.join(ADAPTERS)}.")
        return Role(flag, f"flag --{role}")
    declared = getattr(spec.head, role)
    if spec.base is not None:
        before = getattr(spec.base, role)
        if before != declared:
            raise LLMCrossreviewError(
                f"This branch changed the item's declared {role} from {before or 'unset'} to "
                f"{declared or 'unset'}. A branch may not pick its own {role}; pass --{role} "
                "explicitly."
            )
    if declared is not None:
        if declared not in ADAPTERS:
            raise LLMCrossreviewError(
                f"the item declares {role} {declared!r}; it must be one of {', '.join(ADAPTERS)}."
            )
        return Role(declared, spec.head.role_source)
    if configured is not None:
        return Role(configured, "config [roles]")
    raise LLMCrossreviewError(
        f"No {role} is set: not by --{role}, the item, or [roles] in the policy config."
    )


def resolve(
    config: Config,
    spec: SpecView,
    *,
    builder: str | None,
    reviewer: str | None,
    allow_same_model: bool,
) -> Roles:
    roles = Roles(
        _pick("builder", builder, spec, config.builder),
        _pick("reviewer", reviewer, spec, config.reviewer),
    )
    if roles.same_model:
        if config.same_model != "allow-labelled":
            raise LLMCrossreviewError(
                f"Builder and reviewer are both {roles.builder.adapter}. The policy refuses a "
                'same-model review (roles.same_model = "refuse").'
            )
        if not allow_same_model:
            raise LLMCrossreviewError(
                f"Builder and reviewer are both {roles.builder.adapter}. The policy allows a "
                "labelled same-model review, but only with --allow-same-model."
            )
    return roles


# -- the reviewer's settings, for `roles` -------------------------------------------------


@dataclass(frozen=True)
class ReviewerSetup:
    adapter: str
    settings: Settings | None
    problem: str | None  # why a send could not be made with these settings now


def reviewer_setup(config: Config, adapter: str) -> ReviewerSetup:
    """What a send to this reviewer would use, and where each value comes from. Runs nothing."""
    from .reviewers import claude, codex

    try:
        if adapter == codex.NAME:
            settings = codex.resolve_settings(config.codex, codex.codex_home())
        else:
            settings = claude.resolve_settings(config.claude, claude.config_dir())
    except LLMCrossreviewError as exc:
        return ReviewerSetup(adapter, None, str(exc))
    return ReviewerSetup(adapter, settings, None)


def check_reviewer(git: Git, config: Config, adapter: str, head: str) -> tuple[str, ...]:
    """The reviewer's free checks, without a request: what `review run` would verify first."""
    from .reviewers import claude, codex

    if adapter == codex.NAME:
        codex.require_no_project_config(git.root)
        version = codex.require_verified_version()
        return (f"codex {version} is a verified version",)
    settings = claude.resolve_settings(config.claude, claude.config_dir())
    found = claude.preflight(git, settings, head=head, artifacts_dir=config.artifacts_dir)
    model = found.settings.model
    resolved = f"{settings.model!r} resolves to {model}" if model != settings.model else model
    effort = f", effort {settings.effort}" if settings.effort else ""
    # The preflight's last line names the model too; say it once, with the alias.
    return (*found.checks[:-1], f"model {resolved}{effort}")
