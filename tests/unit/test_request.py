"""The request generator's honesty guards, ported to real temporary git repositories.

The gates run against the working tree while the diff is built from a HEAD pinned to a full
hash. Those are the same code only while the tree stays clean for the whole gate run, so the
tests are mostly about what the generator refuses to say.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from llmcrossreview import request
from llmcrossreview.errors import LLMCrossreviewError
from llmcrossreview.request import HEADER_END, GateFailure

from .conftest import Repo, config_text, section

# -- clean tree ---------------------------------------------------------------------------


def test_a_clean_tree_passes(repo: Repo) -> None:
    request.require_clean_tree(repo.g, when="now")


@pytest.mark.parametrize("kind", ["modified", "untracked", "staged"])
def test_a_dirty_tree_refuses(repo: Repo, kind: str) -> None:
    """Untracked files count: a test runner collects them, and the diff does not show them."""
    if kind == "modified":
        repo.write("src/app.txt", "changed\n")
    elif kind == "untracked":
        repo.write("tests/test_scratch.txt", "scratch\n")
    else:
        repo.write("docs/new.md", "new\n")
        repo.git("add", "docs/new.md")
    with pytest.raises(LLMCrossreviewError) as excinfo:
        request.require_clean_tree(repo.g, when="now")
    assert "not clean" in str(excinfo.value)
    assert "--no-verify" in str(excinfo.value)


def test_untracked_files_hidden_by_git_config_still_refuse(repo: Repo) -> None:
    """`status.showUntrackedFiles=no` hides an untracked file from a plain `git status`."""
    repo.git("config", "status.showUntrackedFiles", "no")
    repo.write("tests/test_hidden.txt", "collected by a test runner\n")
    assert repo.git("status", "--porcelain") == ""  # the hiding is real
    with pytest.raises(LLMCrossreviewError, match="tests/test_hidden.txt"):
        request.require_clean_tree(repo.g, when="now")


def test_the_refusal_lists_paths_but_never_content(repo: Repo) -> None:
    repo.write("src/app.txt", "SECRET-CONTENT-MARKER\n")
    with pytest.raises(LLMCrossreviewError) as excinfo:
        request.require_clean_tree(repo.g, when="now")
    assert "src/app.txt" in str(excinfo.value)
    assert "SECRET-CONTENT-MARKER" not in str(excinfo.value)


def test_a_long_dirty_list_is_cut_short(repo: Repo) -> None:
    for index in range(25):
        repo.write(f"scratch/file{index}.txt", "x\n")
    with pytest.raises(LLMCrossreviewError, match="and 15 more"):
        request.require_clean_tree(repo.g, when="now")


def test_prepare_refuses_a_dirty_tree_before_the_gates(repo: Repo) -> None:
    repo.trust()
    author_path = repo.author()
    repo.write("untracked.txt", "x\n")
    with pytest.raises(LLMCrossreviewError, match="not clean before the gates"):
        repo.prepare(author_path=author_path)


# -- no-verify ----------------------------------------------------------------------------


def _body(result: request.PrepareResult) -> str:
    return result.request_path.read_text(encoding="utf-8")


def test_no_verify_banner_is_plain_on_a_clean_tree(repo: Repo) -> None:
    body = _body(repo.prepare(no_verify=True))
    status = section(body, "## Toolchain gate status")
    assert "**NOT VERIFIED.**" in status
    assert "uncommitted changes" not in status


def test_no_verify_banner_carries_the_dirty_caveat(repo: Repo) -> None:
    author_path = repo.author()
    repo.write("src/app.txt", "uncommitted\n")
    body = _body(repo.prepare(no_verify=True, author_path=author_path))
    status = section(body, "## Toolchain gate status").split("\n", 2)[2].strip()
    assert "uncommitted changes" in status
    assert all(line.startswith(">") for line in status.splitlines())


def test_no_verify_runs_no_gate_and_needs_no_trust(repo: Repo) -> None:
    result = repo.prepare(no_verify=True)
    assert result.gate_run is None
    assert result.manifest["verification"]["state"] == "not-verified"  # type: ignore[index]


# -- gates inside prepare -----------------------------------------------------------------


def test_prepare_runs_the_gates_and_records_the_run(repo: Repo) -> None:
    repo.trust()
    result = repo.prepare()
    assert result.gate_run is not None and result.gate_run.passed
    status = section(_body(result), "## Toolchain gate status")
    assert "`check` — **pass**" in status
    assert "sh -c 'test -f src/app.txt'" in status


def test_prepare_refuses_without_trust(repo: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="never been approved"):
        repo.prepare()


def test_a_failed_gate_writes_no_request(repo: Repo, tmp_path: Path) -> None:
    gates = (
        '[[gates]]\nname = "first-fails"\nrun = ["sh", "-c", "exit 3"]\n'
        '[[gates]]\nname = "second-passes"\nrun = ["true"]\n'
    )
    repo.set_base_config(config_text(gates=gates))
    repo.trust()
    with pytest.raises(GateFailure) as excinfo:
        repo.prepare()
    run = excinfo.value.gate_run
    # prepare runs every gate, so the second one ran even though the first failed
    assert [(r.name, r.status, r.returncode) for r in run.results] == [
        ("first-fails", "FAIL", 3),
        ("second-passes", "PASS", 0),
    ]
    assert not list((repo.root / ".llmcrossreview" / "requests").glob("*"))


def test_a_head_change_during_the_gates_voids_the_request(repo: Repo) -> None:
    """A commit landing mid-run would attach a green result to a revision it never saw."""
    gates = (
        '[[gates]]\nname = "commits"\nrun = ["git", "commit", "-q", "--allow-empty", "-m", "x"]\n'
    )
    repo.set_base_config(config_text(gates=gates))
    repo.trust()
    with pytest.raises(LLMCrossreviewError, match="HEAD changed while the gates were running"):
        repo.prepare()


def test_the_clean_tree_check_runs_after_the_gates_too(repo: Repo) -> None:
    gates = '[[gates]]\nname = "litters"\nrun = ["sh", "-c", "echo x > stray.txt"]\n'
    repo.set_base_config(config_text(gates=gates))
    repo.trust()
    with pytest.raises(LLMCrossreviewError, match="not clean after the gates"):
        repo.prepare()


# -- pins and diffs -----------------------------------------------------------------------


def test_the_request_pins_head_and_the_diff_base_to_full_hashes(repo: Repo) -> None:
    head, base = repo.head(), repo.rev("main")
    assert head != base
    body = _body(repo.prepare(no_verify=True))
    assert f"**Request HEAD:** `{head}`" in body
    assert f"**Pinned diff base:** `{base}`" in body
    assert f"git diff {base}...{head}" in body


def test_the_embedded_diffs_survive_the_pinning(repo: Repo) -> None:
    reviewed = repo.head()
    repo.write("src/app.txt", "hello, fixed\n")
    head = repo.commit("fix")
    base = repo.rev("main")
    body = _body(repo.prepare(round_number=2, previous_reviewed=reviewed, no_verify=True))
    assert f"# Remediation diff (`git diff {reviewed}..{head}`)" in body
    assert f"# Full branch diff for context only (`git diff {base}...{head}`)" in body
    assert "+hello, fixed" in body


def test_the_remediation_section_leads_and_names_the_pinned_head(repo: Repo) -> None:
    reviewed = repo.head()
    repo.write("src/app.txt", "hello, fixed\n")
    head = repo.commit("fix")
    body = _body(repo.prepare(round_number=2, previous_reviewed=reviewed, no_verify=True))
    delta = section(body, "## Previous review and remediation delta")
    assert f"The preceding review examined commit `{reviewed}`" in delta
    assert f"Review request HEAD\n`{head}`" in delta
    assert body.index("## Previous review and remediation delta") < body.index(
        "## Review-round contract"
    )


def test_previous_reviewed_rules(repo: Repo) -> None:
    head = repo.head()
    g = repo.g
    with pytest.raises(LLMCrossreviewError, match="only valid for round 2"):
        request.reviewed_revision(g, 1, "HEAD~1", head=head)
    with pytest.raises(LLMCrossreviewError, match="requires --previous-reviewed"):
        request.reviewed_revision(g, 2, None, head=head)
    with pytest.raises(LLMCrossreviewError, match="resolves to HEAD"):
        request.reviewed_revision(g, 2, "HEAD", head=head)
    repo.git("switch", "-q", "-c", "elsewhere", "main")
    other = repo.commit("unrelated")
    repo.git("switch", "-q", "feat/abc-101")
    with pytest.raises(LLMCrossreviewError, match="must be an ancestor"):
        request.reviewed_revision(g, 3, other, head=head)
    assert request.reviewed_revision(g, 4, "HEAD~1", head=head) == repo.rev("HEAD~1")


def test_the_ancestry_check_uses_the_pinned_head(repo: Repo) -> None:
    """Resolving HEAD twice is how a request names one revision and validates another."""
    pinned = repo.head()
    repo.write("later.txt", "x\n")
    repo.commit("later")  # HEAD moves on; the pinned value must still be what is checked
    with pytest.raises(LLMCrossreviewError, match="resolves to HEAD"):
        request.reviewed_revision(repo.g, 2, pinned, head=pinned)


def test_the_request_ends_with_the_nonce_and_the_manifest_records_it(repo: Repo) -> None:
    result = repo.prepare(no_verify=True)
    data = result.request_path.read_bytes()
    last = data.decode().rstrip("\n").splitlines()[-1]
    assert last == f"Request end marker: {result.manifest['end_marker']}"
    assert result.manifest["request"]["sha256"] == hashlib.sha256(data).hexdigest()  # type: ignore[index]
    header, body = data.decode().split(HEADER_END + "\n", 1)
    body = body[1:]  # the blank line after the marker belongs to the header
    assert f"**Content SHA-256:** `{hashlib.sha256(body.encode()).hexdigest()}`" in header


def test_the_manifest_records_every_pin(repo: Repo) -> None:
    result = repo.prepare(no_verify=True)
    manifest = json.loads(result.manifest_path.read_text())
    assert manifest == result.manifest
    assert manifest["head"] == repo.head()
    assert manifest["diff_base"] == {"ref": "main", "commit": repo.rev("main")}
    assert manifest["policy"]["commit"] == repo.rev("main")
    assert manifest["policy"]["source"] == "base"
    assert manifest["roles"]["builder"] == {"adapter": "claude", "source": "config [roles]"}
    assert manifest["roles"]["builder_verified"] is False
    assert manifest["contract"]["id"] == "bounded-rounds@1"
    assert manifest["cycle"] == 1 and manifest["round"] == 1
    assert manifest["tool_version"] == "0.1.0"


def test_the_full_diff_is_never_truncated(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = "".join(f"line {index}\n" for index in range(20000))
    repo.write("src/big.txt", lines)
    repo.commit("big")
    monkeypatch.setattr(request, "LARGE_REQUEST_BYTES", 1000)
    result = repo.prepare(no_verify=True)
    body = _body(result)
    assert "+line 0\n" in body and "+line 19999\n" in body
    assert any("not truncated" in warning for warning in result.warnings)


def test_pinned_diff_settings_override_local_git_config(repo: Repo) -> None:
    repo.git("config", "diff.noprefix", "true")
    repo.git("config", "diff.external", "/bin/false")
    repo.git("config", "diff.mnemonicPrefix", "true")
    repo.write(".gitattributes", "*.txt diff=upper\n")
    repo.git("config", "diff.upper.textconv", "tr a-z A-Z")
    repo.commit("attributes")
    body = _body(repo.prepare(no_verify=True))
    assert "diff --git a/src/app.txt b/src/app.txt" in body
    assert "+hello" in body and "+HELLO" not in body


def test_non_utf8_content_round_trips_byte_for_byte(repo: Repo) -> None:
    (repo.root / "src" / "latin1.txt").write_bytes(b"caf\xe9\n")
    repo.commit("latin-1")
    result = repo.prepare(no_verify=True)
    assert b"+caf\xe9\n" in result.request_path.read_bytes()


def test_an_empty_branch_warns(repo: Repo) -> None:
    result = repo.prepare(no_verify=True, diff_base="HEAD")
    assert any("is empty" in warning for warning in result.warnings)


# -- outputs are never overwritten --------------------------------------------------------


def test_a_second_prepare_never_overwrites_the_first(repo: Repo) -> None:
    author_path = repo.author()
    first = repo.prepare(no_verify=True, author_path=author_path)
    first_bytes = first.request_path.read_bytes()
    second = repo.prepare(no_verify=True, author_path=author_path)
    assert second.request_path != first.request_path
    assert second.request_path.name == "REVIEW_ABC-101_c1_r1_claude-codex-2.request.md"
    assert second.manifest_path.name == "REVIEW_ABC-101_c1_r1_claude-codex-2.manifest.json"
    assert first.request_path.read_bytes() == first_bytes


def test_a_request_without_its_manifest_is_still_never_overwritten(repo: Repo) -> None:
    """A request file left behind without a manifest (an interrupted run) is kept as is."""
    stray = repo.root / ".llmcrossreview/requests/REVIEW_ABC-101_c1_r1_claude-codex.request.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("left behind\n")
    result = repo.prepare(no_verify=True)
    assert result.request_path.name == "REVIEW_ABC-101_c1_r1_claude-codex-2.request.md"
    assert stray.read_text() == "left behind\n"
    assert not (stray.parent / "REVIEW_ABC-101_c1_r1_claude-codex.manifest.json").exists()


def test_the_author_text_reaches_the_request_verbatim(repo: Repo) -> None:
    text = "We kept one file.\n\n- A TODO in prose is fine.\n- `<!-- not a marker -->` too."
    author_path = repo.author(fill={"decisions": text})
    body = _body(repo.prepare(no_verify=True, author_path=author_path))
    assert text in section(body, "## Deliberate choices / out of scope")


def test_a_draft_is_labelled_and_named_so(repo: Repo) -> None:
    from llmcrossreview import author

    config = repo.policy().config
    path = author.init(repo.g, config, "ABC-101", cycle=1, round_number=1)
    result = repo.prepare(draft=True, author_path=path)
    assert result.request_path.name.endswith(".request.draft.md")
    assert result.manifest["draft"] is True
    assert result.manifest["author"]["unfilled"] == ["decisions", "risks"]  # type: ignore[index]
    assert "**DRAFT.**" in _body(result)


def test_flag_combinations_are_refused(repo: Repo) -> None:
    author_path = repo.author()
    with pytest.raises(LLMCrossreviewError, match="mutually exclusive"):
        repo.prepare(no_verify=True, draft=True, author_path=author_path)
    with pytest.raises(LLMCrossreviewError, match="--gate-run cannot be combined"):
        repo.prepare(no_verify=True, gate_run="20260101T000000Z-00000000", author_path=author_path)
