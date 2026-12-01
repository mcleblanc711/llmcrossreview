"""Contract `bounded-rounds@1` and role resolution."""

from __future__ import annotations

from importlib import resources
import json

import pytest

from llmcrossreview import contracts
from llmcrossreview.errors import LLMCrossreviewError

from .conftest import Repo, config_text, section

# Released contracts are immutable. If this changes, the change is a new contract version.
BOUNDED_ROUNDS_1_DIGEST = "f7efdbdb257e0a4d8a8aeaec3c2430c293941500aaf61db3eb29de3de392edad"

CODEX = contracts.load("bounded-rounds@1").evidence_values("claude", "codex")


@pytest.fixture
def contract() -> contracts.Contract:
    return contracts.load("bounded-rounds@1")


def test_the_released_contract_is_unchanged(contract: contracts.Contract) -> None:
    assert contract.digest == BOUNDED_ROUNDS_1_DIGEST


def test_the_templates_name_no_model() -> None:
    root = resources.files("llmcrossreview.contracts").joinpath("bounded_rounds_1")
    names = [entry.name for entry in root.iterdir() if entry.name.endswith(".md")]
    assert names, "no contract files found"
    for name in names:
        text = root.joinpath(name).read_text(encoding="utf-8")
        for word in ("Claude", "GPT", "Codex", "OpenAI", "Anthropic"):
            assert word.casefold() not in text.casefold(), (name, word)


def test_an_unknown_contract_is_refused() -> None:
    with pytest.raises(LLMCrossreviewError, match="unknown contract"):
        contracts.load("bounded-rounds@9")


@pytest.mark.parametrize(
    ("round_number", "expected", "unexpected"),
    [
        (1, "implementation review", "stopping rule is active"),
        (2, "remediation review", "stopping rule is active"),
        (3, "stopping rule is active", "implementation review"),
        (9, "stopping rule is active", "implementation review"),
    ],
)
def test_review_policy_changes_after_the_remediation_round(
    contract: contracts.Contract, round_number: int, expected: str, unexpected: str
) -> None:
    policy = contract.round_policy(round_number, **CODEX).casefold()
    assert expected in policy
    assert unexpected not in policy


def test_post_remediation_output_requires_approval_without_a_qualified_blocker(
    contract: contracts.Contract,
) -> None:
    output = contract.output_format(3, **CODEX)
    assert "verdict must be APPROVE" in output
    assert "violated acceptance criterion" in output
    assert "reachable path" in output
    assert "deterministic reproduction" in output
    assert "backlog title" in output
    assert "verdict must be APPROVE" not in contract.output_format(2, **CODEX)


def test_every_round_carries_the_three_scope_tests(contract: contracts.Contract) -> None:
    for round_number in (1, 2, 3, 9):
        policy = contract.round_policy(round_number, **CODEX)
        assert "threat model" in policy.casefold(), round_number
        assert "pre-existing condition" in policy.casefold(), round_number
        assert "Reviewed revision" in policy, round_number
        assert "backlog" in policy.casefold(), round_number


def test_branch_causality_is_not_a_flat_pre_existing_code_exemption(
    contract: contracts.Contract,
) -> None:
    for round_number in (1, 2, 3, 9):
        policy = contract.round_policy(round_number, **CODEX)
        causality = policy[policy.index("**Branch causality.**") :].split("\n- ")[0]
        assert "neither depends on it nor materially increases" in causality, round_number
        assert "state the before/after exposure" in causality, round_number


def test_the_reviewed_commit_is_demanded_before_the_verdict(contract: contracts.Contract) -> None:
    for round_number in (1, 2, 3):
        output = contract.output_format(round_number, **CODEX)
        assert output.index("**Reviewed commit**") < output.index("**Verdict**")
        assert output.index("Reviewed commit: <") < output.index("Verdict: <")
        assert output.index("Verdict: <") < output.index("Request end marker: <")
        assert "INSUFFICIENT EVIDENCE" in output
        assert "the round is void" in output


def test_a_round_below_one_is_refused(contract: contracts.Contract) -> None:
    with pytest.raises(LLMCrossreviewError):
        contract.round_policy(0, **CODEX)


def test_the_contracts_cross_references_point_the_right_way(repo: Repo) -> None:
    body = repo.prepare(no_verify=True).request_path.read_text()
    contract = body.index("Check three scope tests")
    conventions = body.index("## Standing conventions this branch must honor")
    output_format = body.index("## Output format")
    assert contract < conventions < output_format
    assert "boundary above" not in body[:conventions].casefold()


# -- both role pairs ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("builder", "reviewer", "present", "absent"),
    [
        ("claude", "codex", "deterministic reproduction by execution", "not executed"),
        ("codex", "claude", 'labelled "not executed"', "by execution"),
    ],
)
def test_both_role_pairs_render_the_right_evidence_standard(
    repo: Repo, builder: str, reviewer: str, present: str, absent: str
) -> None:
    result = repo.prepare(no_verify=True, builder=builder, reviewer=reviewer)
    body = result.request_path.read_text()
    evidence = section(body, "## Evidence standard")
    assert present in evidence
    assert absent not in evidence
    names = {"claude": "Claude", "codex": "Codex"}
    assert f"You, {names[reviewer]}, are reviewing code built by {names[builder]}." in evidence
    assert f"another AI model ({names[builder]})" in body
    assert result.request_path.name == f"REVIEW_ABC-101_c1_r1_{builder}-{reviewer}.request.md"
    contract = section(body, "## Review-round contract")
    if reviewer == "claude":
        assert "static trace (not executed)" in contract
        assert "deterministic reproduction" not in contract
    else:
        assert "deterministic reproduction" in contract


def test_role_precedence_and_sources(repo: Repo) -> None:
    result = repo.prepare(no_verify=True)
    assert result.roles.builder.source == "config [roles]"
    flagged = repo.prepare(
        no_verify=True, reviewer="claude", builder="codex",
        author_path=repo.root / ".llmcrossreview/author/ABC-101_c1_r1.md",
    )  # fmt: skip
    assert flagged.roles.reviewer.source == "flag --reviewer"
    body = flagged.request_path.read_text()
    assert "**Builder:** codex (from flag --builder; declared, not verified)" in body


def test_an_item_declaration_beats_the_config(repo: Repo) -> None:
    config = config_text().replace('group = "Epic"', 'group = "Epic"\nreviewer = "Reviewer"')
    repo.git("switch", "-q", "main")
    repo.write(".llmcrossreview.toml", config)
    backlog = (repo.root / "docs/backlog.csv").read_text().splitlines()
    backlog[0] += ",Reviewer"
    backlog[1] += ",claude"
    backlog[2] += ","
    repo.write("docs/backlog.csv", "\n".join(backlog) + "\n")
    repo.commit("declare")
    repo.git("switch", "-q", "feat/abc-101")
    repo.git("rebase", "-q", "main")
    result = repo.prepare(no_verify=True, builder="codex")
    assert result.roles.reviewer.adapter == "claude"
    assert result.roles.reviewer.source == "item (docs/backlog.csv row)"
    # The branch changes its own item's reviewer: refused unless a flag settles it.
    repo.write(
        "docs/backlog.csv",
        (repo.root / "docs/backlog.csv").read_text().replace(",claude", ",codex"),
    )
    repo.commit("swap reviewer")
    with pytest.raises(LLMCrossreviewError, match="may not pick its own reviewer"):
        repo.prepare(
            no_verify=True, builder="claude", author_path=result.manifest["author"]["path"]
        )  # type: ignore[index]


def test_an_unset_role_is_refused(repo: Repo) -> None:
    repo.set_base_config(config_text(roles='builder = "claude"\n'))
    with pytest.raises(LLMCrossreviewError, match="No reviewer is set"):
        repo.prepare(no_verify=True)


def test_same_model_is_refused_by_default(repo: Repo) -> None:
    author_path = repo.author()
    with pytest.raises(LLMCrossreviewError, match="refuses a same-model review"):
        repo.prepare(
            no_verify=True, reviewer="claude", allow_same_model=True, author_path=author_path
        )


def test_same_model_needs_policy_and_flag_and_is_labelled(repo: Repo) -> None:
    repo.set_base_config(
        config_text(
            roles='builder = "claude"\nreviewer = "claude"\nsame_model = "allow-labelled"\n'
        )
    )
    author_path = repo.author()
    with pytest.raises(LLMCrossreviewError, match="only with --allow-same-model"):
        repo.prepare(no_verify=True, author_path=author_path)
    result = repo.prepare(no_verify=True, allow_same_model=True, author_path=author_path)
    body = result.request_path.read_text()
    assert "**SAME-MODEL.**" in body
    assert body.count("**SAME-MODEL**") == 2  # on both role lines of the header
    assert json.loads(result.manifest_path.read_text())["roles"]["same_model"] is True
