"""The command line, run as a subprocess with no controlling terminal."""

from __future__ import annotations

import json
from pathlib import Path

from .conftest import Repo, config_text


def test_init_writes_a_config_and_never_overwrites_it(tmp_path: Path) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    result = repo.cli("init", "--preset", "python", "--spec", "csv")
    assert result.returncode == 0, result.stderr
    assert "Add `.llmcrossreview/` to .gitignore" in result.stdout
    written = (root / ".llmcrossreview.toml").read_text()
    assert '["uv", "run", "pytest", "-q"]' in written
    again = repo.cli("init")
    assert again.returncode == 2 and "never overwritten" in again.stderr
    assert (root / ".llmcrossreview.toml").read_text() == written


def test_config_show_at_the_policy_ref(repo: Repo) -> None:
    repo.write(".llmcrossreview.toml", config_text().replace('name = "example"', 'name = "edited"'))
    repo.commit("edit")
    here = repo.cli("config", "show")
    at_ref = repo.cli("config", "show", "--ref")
    assert '"project_name": "edited"' in here.stdout
    assert '"project_name": "example"' in at_ref.stdout
    assert "executable digest" in at_ref.stdout


def test_gates_list_and_run(repo: Repo) -> None:
    listed = repo.cli("gates", "list")
    assert listed.returncode == 0
    assert "NOT trusted" in listed.stdout
    repo.trust()
    ran = repo.cli("gates", "run")
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "check" in ran.stdout and "PASS" in ran.stdout
    (repo.root / "src/app.txt").unlink()
    repo.commit("remove the file the gate needs")
    failed = repo.cli("gates", "run")
    assert failed.returncode == 1
    assert "FAIL (exit 1)" in failed.stdout


def test_review_prepare_prints_roles_with_sources(repo: Repo) -> None:
    repo.trust()
    assert repo.cli("author", "init", "ABC-101", "--round", "1").returncode == 0
    path = repo.root / ".llmcrossreview/author/ABC-101_c1_r1.md"
    text = path.read_text()
    text = text.replace("<!-- LLMCROSSREVIEW:UNFILLED:decisions -->", "Choices.")
    text = text.replace("<!-- LLMCROSSREVIEW:UNFILLED:risks -->", "none")
    path.write_text(text)
    checked = repo.cli("author", "check", str(path))
    assert checked.returncode == 0, checked.stderr
    result = repo.cli("review", "prepare", "ABC-101", "--author", str(path), "--reviewer", "codex")
    assert result.returncode == 0, result.stderr
    assert "builder:  claude  (from config [roles]; declared, not verified)" in result.stdout
    assert "reviewer: codex  (from flag --reviewer)" in result.stdout
    manifest_line = next(
        line for line in result.stdout.splitlines() if line.startswith("manifest:")
    )
    manifest = json.loads((repo.root / manifest_line.split()[1]).read_text())
    assert manifest["verification"]["state"] == "gates-passed"


def test_review_prepare_reports_a_failed_gate(repo: Repo) -> None:
    repo.trust()
    path = repo.author()
    (repo.root / "src/app.txt").unlink()
    repo.commit("break")
    result = repo.cli("review", "prepare", "ABC-101", "--author", str(path))
    assert result.returncode == 1
    assert "no review request was written" in result.stderr
