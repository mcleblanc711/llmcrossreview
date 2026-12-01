"""The author file, and config validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from llmcrossreview import author
from llmcrossreview.config import parse_config, version_satisfies
from llmcrossreview.errors import LLMCrossreviewError

from .conftest import Repo, config_text


def fresh(repo: Repo, round_number: int = 1) -> Path:
    return author.init(repo.g, repo.policy().config, "ABC-101", cycle=1, round_number=round_number)


def check(repo: Repo, path: Path, **kwargs: object) -> author.AuthorFile:
    return author.parse(path, repo.policy().config, item="ABC-101", **kwargs)  # type: ignore[arg-type]


def fill(path: Path, **values: str) -> None:
    text = path.read_text()
    for section_id, value in values.items():
        text = text.replace(author.unfilled_marker(section_id), value)
    path.write_text(text)


# -- init ---------------------------------------------------------------------------------


def test_init_writes_one_slot_per_applicable_section(repo: Repo) -> None:
    round1 = fresh(repo).read_text()
    assert round1.count("<!-- llmcrossreview:section ") == 2
    assert author.unfilled_marker("decisions") in round1
    assert author.unfilled_marker("dispositions") not in round1
    round2 = fresh(repo, round_number=2).read_text()
    assert author.unfilled_marker("dispositions") in round2
    assert fresh(repo, round_number=3).name == "ABC-101_c1_r3.md"


def test_author_text_is_never_overwritten(repo: Repo) -> None:
    """The bug this tool exists to fix: regenerating dropped the author's text."""
    path = fresh(repo)
    fill(path, decisions="Precious reasoning.", risks="none")
    before = path.read_bytes()
    with pytest.raises(LLMCrossreviewError, match="never overwritten"):
        fresh(repo)
    repo.prepare(no_verify=True, author_path=path)
    assert path.read_bytes() == before
    result = repo.cli("author", "init", "ABC-101", "--round", "1")
    assert result.returncode == 2
    assert path.read_bytes() == before


# -- checks -------------------------------------------------------------------------------


def test_unfilled_slots_are_refused(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="Done.")
    with pytest.raises(LLMCrossreviewError, match="unfilled section"):
        check(repo, path)
    result = repo.cli("review", "prepare", "ABC-101", "--author", str(path), "--no-verify")
    assert result.returncode == 2 and "unfilled section(s): risks" in result.stderr


def test_none_is_a_valid_answer_and_todo_in_prose_is_fine(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="TODO(later): the word TODO is prose here.", risks="none")
    parsed = check(repo, path)
    assert parsed.text("risks") == "none"
    assert parsed.text("decisions") == "TODO(later): the word TODO is prose here."


def test_an_empty_section_is_refused(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="<!-- just a comment -->", risks="none")
    with pytest.raises(LLMCrossreviewError, match="section 'decisions' is empty"):
        check(repo, path)


def test_a_missing_section_is_refused(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="x", risks="none")
    text = path.read_text()
    path.write_text(text[: text.index("<!-- llmcrossreview:section risks -->")])
    with pytest.raises(LLMCrossreviewError, match="missing section 'risks'"):
        check(repo, path)


def test_unknown_duplicate_and_premature_sections_are_refused(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="x", risks="none")
    base = path.read_text()
    cases = {
        "unknown section 'extra'": "\n<!-- llmcrossreview:section extra -->\ntext\n",
        "appears more than once": "\n<!-- llmcrossreview:section risks -->\nagain\n",
        "does not apply to round 1": "\n<!-- llmcrossreview:section dispositions -->\nx\n",
        "malformed section marker": "\n<!-- llmcrossreview:section Bad Id -->\nx\n",
    }
    for message, extra in cases.items():
        path.write_text(base + extra)
        with pytest.raises(LLMCrossreviewError, match=message):
            check(repo, path)


def test_text_before_the_first_section_is_refused(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="x", risks="none")
    lines = path.read_text().split("\n")
    lines.insert(1, "Stray text the author meant for a section.")
    path.write_text("\n".join(lines))
    with pytest.raises(LLMCrossreviewError, match="text before the first section"):
        check(repo, path)


def test_the_header_binds_item_and_round(repo: Repo) -> None:
    path = fresh(repo)
    fill(path, decisions="x", risks="none")
    with pytest.raises(LLMCrossreviewError, match="is for ABC-101, not ABC-102"):
        author.parse(path, repo.policy().config, item="ABC-102")
    path.write_text(path.read_text().replace("<!-- llmcrossreview:author", "<!-- other", 1))
    with pytest.raises(LLMCrossreviewError, match="does not start with"):
        check(repo, path)


def test_prepare_takes_the_round_from_the_author_file(repo: Repo) -> None:
    reviewed = repo.head()
    repo.write("src/app.txt", "fixed\n")
    repo.commit("fix")
    path = fresh(repo, round_number=2)
    fill(path, decisions="x", risks="none", dispositions="B1 fixed.")
    result = repo.prepare(no_verify=True, author_path=path, previous_reviewed=reviewed)
    body = result.request_path.read_text()
    assert result.manifest["round"] == 2
    assert "(round 2)" in body.splitlines()[0]
    assert "## Prior findings and remediation\n\nB1 fixed." in body


def test_a_draft_may_be_unfilled(repo: Repo) -> None:
    path = fresh(repo)
    parsed = check(repo, path, allow_unfilled=True)
    assert parsed.unfilled == ("decisions", "risks")


# -- config -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda t: "surprise = 1\n" + t, r"unknown key\(s\): surprise"),
        (lambda t: t + "surprise = 1\n", r"unknown key\(s\): policy.surprise"),
        (lambda t: t.replace('name = "example"', 'name = "example"\nbranch = "x"'),
         r"unknown key\(s\): project.branch"),
        (lambda t: t.replace('run = ["sh"', 'shell = true\nrun = ["sh"'),
         r"unknown key\(s\): gates\[0\].shell"),
        (lambda t: t.replace('run = ["sh", "-c", "test -f src/app.txt"]', 'run = "make test"'),
         "must be list"),
        (lambda t: t.replace('run = ["sh", "-c", "test -f src/app.txt"]', "run = []"),
         "argument array, never a shell string"),
        (lambda t: t.replace('">=0.1,<0.2"', '">=0.2"'), "requires llmcrossreview >=0.2"),
        (lambda t: t.replace('provider = "csv"', 'provider = "jira"'), "spec.provider"),
        (lambda t: t.replace('reviewer = "codex"', 'reviewer = "gpt"'), "roles.reviewer"),
        (lambda t: t.replace('"docs/context.md"', '"../outside.md"'), "relative path inside"),
        (lambda t: t.replace('"docs/context.md"', '"/etc/passwd"'), "relative path inside"),
        (lambda t: t.replace("[0-9]{3,4}", "[0-9"), "not a valid regex"),
        (lambda t: t.replace('run = ["sh"', 'timeout_s = true\nrun = ["sh"'), "must be an integer"),
        (lambda t: t.replace('acceptance = "Acceptance Criteria"\n', ""), "must map acceptance"),
        (lambda t: t + '\n[[gates]]\nname = "check"\nrun = ["true"]\n', "duplicate gate name"),
    ],
)  # fmt: skip
def test_bad_config_is_refused(mutate, message: str) -> None:  # noqa: ANN001
    with pytest.raises(LLMCrossreviewError, match=message):
        parse_config(mutate(config_text()))


def test_the_example_config_parses() -> None:
    config = parse_config(config_text())
    assert config.gates[0].run == ("sh", "-c", "test -f src/app.txt")
    assert config.spec.column("acceptance") == "Acceptance Criteria"
    assert [s.id for s in config.author_sections] == ["decisions", "risks", "dispositions"]


def test_configured_author_sections(repo: Repo) -> None:
    sections = (
        '[[review.author_sections]]\nid = "choices"\nheading = "Choices"\n'
        '[[review.author_sections]]\nid = "followup"\nheading = "Follow-up"\nfrom_round = 2\n'
    )
    config = parse_config(config_text(review_extra=sections))
    assert [(s.id, s.from_round) for s in config.author_sections] == [
        ("choices", 1),
        ("followup", 2),
    ]


@pytest.mark.parametrize(
    ("version", "spec", "ok"),
    [("0.1.0", ">=0.1,<0.2", True), ("0.2.0", ">=0.1,<0.2", False), ("0.1.5", "==0.1.5", True),
     ("0.1.5", "!=0.1.5", False), ("1.0", ">0.9", True)],
)  # fmt: skip
def test_version_ranges(version: str, spec: str, ok: bool) -> None:
    assert version_satisfies(version, spec) is ok


def test_presets_parse(repo: Repo) -> None:
    from llmcrossreview import presets

    for preset in presets.GATES:
        for spec in ("csv", "brief"):
            parse_config(
                presets.render(preset=preset, spec=spec, name="x", base="main",
                               builder="claude", reviewer="codex")
            )  # fmt: skip
