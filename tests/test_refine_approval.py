"""CLI refine requires approval of a grounded plan before executing or publishing."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import main as m
from agent import plan_validation
from agent.config import ProjectConfig
from tests.plan_fixtures import valid_plan


@pytest.mark.parametrize(
    ("interactive", "answer", "approved"),
    [(True, "yes", True), (True, "no", False), (True, "", False), (False, "", False)],
)
def test_cli_refine_approval_before_execution_and_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    interactive: bool, answer: str, approved: bool,
) -> None:
    repo = tmp_path / "demo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)

    events: list[str] = []
    plan = valid_plan()
    config = ProjectConfig(name="demo", purpose="Exports rows", users="Analysts", stage="active")
    monkeypatch.setattr(m, "clone_repo", lambda *_args: True)
    monkeypatch.setattr(m, "load_config", lambda _path: config)

    def evaluate(*_args: object) -> dict:
        events.append("evaluate")
        return {"score": 72, "findings": []}

    def planning(*_args: object, **_kwargs: object) -> dict:
        events.append("plan")
        return plan

    def approve(_prompt: str) -> str:
        events.append("approval")
        output = capsys.readouterr().out
        assert '"findings"' in output and "serialize_csv" in output
        return answer

    def execute(*_args: object, **_kwargs: object) -> dict:
        events.append("execute")
        (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
        return {"status": "completed"}

    branch = Mock(side_effect=lambda *_args: events.append("branch") or True)
    push = Mock(return_value=True)
    pr = Mock(side_effect=lambda *_args, **_kwargs: events.append("pr") or True)
    monkeypatch.setattr(m, "evaluate_project", evaluate)
    monkeypatch.setattr(m, "plan_project", planning)
    monkeypatch.setattr("sys.stdin.isatty", lambda: interactive)
    monkeypatch.setattr("builtins.input", approve)
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://example.test")
    monkeypatch.setattr("agent.foundry_agent.open_foundry_clients", lambda _endpoint: (SimpleNamespace(), object()))
    monkeypatch.setattr("agent.foundry_agent.create_agent", lambda *_args, **_kwargs: "agent")
    monkeypatch.setattr("agent.foundry_agent.run_agent", execute)
    monkeypatch.setattr("agent.foundry_agent._handle_run_tests", lambda *_args: json.dumps({"passed": True}))
    monkeypatch.setattr("agent.tools.github_tools.create_branch", branch)
    monkeypatch.setattr("agent.tools.github_tools.commit_and_push", push)
    monkeypatch.setattr("agent.tools.github_tools.create_pr", pr)
    monkeypatch.setattr(
        "sys.argv", ["autorefine", "--repo", "owner/demo", "--mode", "refine", "--workdir", str(tmp_path)],
    )

    m.main()

    assert events[:2] == ["evaluate", "plan"]
    if approved:
        assert events == ["evaluate", "plan", "approval", "branch", "execute", "pr"]
        push.assert_called_once()
        pr.assert_called_once()
    else:
        assert events == (["evaluate", "plan", "approval"] if interactive else ["evaluate", "plan"])
        branch.assert_not_called()
        push.assert_not_called()
        pr.assert_not_called()


def test_invalid_plan_is_not_approved_or_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "demo"
    repo.mkdir()
    plan = valid_plan()
    plan["improvements"][0]["approach"] = "Edit missing.py to change serialization."
    config = ProjectConfig(name="demo", purpose="Exports rows", users="Analysts", stage="active")
    monkeypatch.setattr(m, "clone_repo", lambda *_args: True)
    monkeypatch.setattr(m, "load_config", lambda _path: config)
    monkeypatch.setattr(m, "evaluate_project", lambda *_args: {"score": 72, "findings": []})
    monkeypatch.setattr(m, "plan_project", lambda *_args, **_kwargs: plan)
    approval = Mock(return_value="yes")
    execution = Mock()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", approval)
    monkeypatch.setattr(m, "refine_project", execution)
    monkeypatch.setattr(
        "sys.argv", ["autorefine", "--repo", "owner/demo", "--mode", "refine", "--workdir", str(tmp_path)],
    )

    m.main()

    approval.assert_not_called()
    execution.assert_not_called()


def test_incomplete_repository_index_cannot_approve_refine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "demo"
    repo.mkdir()
    config = ProjectConfig(name="demo", purpose="Exports rows", users="Analysts", stage="active")
    monkeypatch.setattr(m, "clone_repo", lambda *_args: True)
    monkeypatch.setattr(m, "load_config", lambda _path: config)
    monkeypatch.setattr(m, "evaluate_project", lambda *_args: {"score": 72, "findings": []})
    monkeypatch.setattr(m, "plan_project", lambda *_args, **_kwargs: valid_plan())
    tree = replace(plan_validation.scan_repo(repo), complete=False)
    scan = Mock(return_value=tree)
    monkeypatch.setattr(plan_validation, "scan_repo", scan)
    approval = Mock(return_value="yes")
    execution = Mock()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", approval)
    monkeypatch.setattr(m, "refine_project", execution)
    monkeypatch.setattr(
        "sys.argv", ["autorefine", "--repo", "owner/demo", "--mode", "refine", "--workdir", str(tmp_path)],
    )

    m.main()

    scan.assert_called_once_with(repo)
    approval.assert_not_called()
    execution.assert_not_called()
