"""Tests for issue #idea-add-unit-tests-for-agent-main-and-foundry-agent."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.config import ProjectConfig
from agent.main import evaluate_project, load_config, load_repos_from_manifest, main
from agent.tools.quality_tools import QualityCoverage
from tests.plan_fixtures import valid_plan


@pytest.fixture
def project_config() -> ProjectConfig:
    return ProjectConfig(
        name="demo",
        purpose="Test project",
        users="Developers",
        stage="mvp",
        goals=["Ship tests"],
        similar=[],
        quality=["tests"],
    )


def test_load_repos_from_manifest_filters_archived(tmp_path: Path) -> None:
    manifest = tmp_path / "workspace-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "projects": [
                    {"repo": "owner/active", "status": "active"},
                    {"repo": "owner/archived", "status": "archived"},
                    {"repo": "owner/default-active"},
                ]
            }
        ),
        encoding="utf-8",
    )

    repos = load_repos_from_manifest(manifest)
    assert repos == ["owner/active", "owner/default-active"]


def test_load_repos_from_manifest_skips_finished_projects(tmp_path: Path) -> None:
    """A finished project must stop attracting new work.

    Only `archived` was skipped before, so amberRepublic - `status: complete` - kept
    being evaluated and kept having ideas filed, approved and assigned to the coding
    agent. That cascade ran 191 times in one month for 545 billable Actions minutes,
    on a project nobody had asked to change.
    """
    manifest = tmp_path / "workspace-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "projects": [
                    {"repo": "owner/active", "status": "active"},
                    {"repo": "owner/mvp", "status": "mvp"},
                    {"repo": "owner/complete", "status": "complete"},
                    {"repo": "owner/archived", "status": "archived"},
                    {"repo": "owner/deleted", "status": "deleted"},
                ]
            }
        ),
        encoding="utf-8",
    )

    assert load_repos_from_manifest(manifest) == ["owner/active", "owner/mvp"]


def test_load_config_reads_project_yaml(tmp_path: Path) -> None:
    project_dir = tmp_path / "demo"
    project_dir.mkdir()
    (project_dir / "project.yaml").write_text(
        "\n".join(
            [
                "name: demo",
                "purpose: tests",
                "users: devs",
                "stage: mvp",
                "quality:",
                "  - tests",
            ]
        ),
        encoding="utf-8",
    )

    loaded = load_config(project_dir)
    assert loaded is not None
    assert loaded.name == "demo"
    assert loaded.quality == ["tests"]


@pytest.mark.parametrize(
    ("document", "root_type"),
    [("", "NoneType"), ("a scalar", "str"), ("- first\n- second\n", "list")],
)
def test_manifest_continues_after_malformed_project_yaml(
    tmp_path: Path, document: str, root_type: str, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = tmp_path / "workspace-manifest.json"
    manifest.write_text(
        json.dumps({"projects": [{"repo": "owner/bad"}, {"repo": "owner/good"}]}),
        encoding="utf-8",
    )
    for name, card in [("bad", document), ("good", "name: good\n")]:
        project_dir = tmp_path / name
        project_dir.mkdir()
        (project_dir / "project.yaml").write_text(card, encoding="utf-8")

    with (
        patch("sys.argv", [
            "autorefine", "--manifest", str(manifest),
            "--mode", "evaluate", "--workdir", str(tmp_path),
        ]),
        patch("agent.main.clone_repo", return_value=True) as clone,
        patch("agent.main.evaluate_project", return_value={"score": 100}) as evaluate,
    ):
        main()

    assert [call.args[0] for call in clone.call_args_list] == ["owner/bad", "owner/good"]
    evaluate.assert_called_once()
    assert evaluate.call_args.args[0] == tmp_path / "good"
    assert evaluate.call_args.args[1].name == "good"
    assert str(tmp_path / "bad" / "project.yaml") in caplog.text
    assert "ValueError" in caplog.text
    assert "mapping" in caplog.text
    assert root_type in caplog.text
    assert json.loads(capsys.readouterr().out) == {"score": 100}


@pytest.mark.parametrize(
    "mode", ["evaluate", "plan", "refine", "health-scan", "dashboard", "onboarding"]
)
def test_main_accepts_valid_modes(
    tmp_path: Path, project_config: ProjectConfig, mode: str
) -> None:
    argv = [
        "autorefine",
        "--repo",
        "owner/repo",
        "--mode",
        mode,
        "--workdir",
        str(tmp_path),
    ]
    with (
        patch("sys.argv", argv),
        patch("agent.main.clone_repo", return_value=True),
        patch("agent.main.load_config", return_value=project_config),
        patch("agent.main.evaluate_project", return_value={"findings": [], "score": 100}),
        patch("agent.main.plan_project", return_value={"improvements": [], "score": 100}),
        patch("agent.main.refine_project", return_value=False),
        patch("agent.main.run_health_scan_mode"),
        patch("agent.main.run_dashboard_mode"),
        patch("agent.main.run_onboarding_mode"),
        patch("builtins.print"),
    ):
        main()


def test_main_rejects_invalid_mode() -> None:
    with patch("sys.argv", ["autorefine", "--repo", "owner/repo", "--mode", "bad"]):
        with pytest.raises(SystemExit, match="2"):
            main()


@pytest.mark.parametrize("mode", ["plan", "refine", "file-ideas"])
def test_incomplete_project_card_is_reported_and_not_planned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    """A card without purpose and users must not reach the planner.

    from_yaml turns the absent fields into "", so planning used to run on an empty
    project description and return a low-context plan instead of telling the user
    which fields to add.
    """
    monkeypatch.setenv("AUTOREFINE_FUNCTIONAL_MODE", "propose")
    project_dir = tmp_path / "repo"
    project_dir.mkdir()
    (project_dir / "project.yaml").write_text(
        "name: repo\nstage: active\ngoals:\n  - Ship\n", encoding="utf-8"
    )
    with (
        patch("sys.argv", [
            "autorefine", "--repo", "owner/repo", "--mode", mode, "--workdir", str(tmp_path),
        ]),
        patch("agent.main.clone_repo", return_value=True),
        patch("agent.main.evaluate_project", return_value={"findings": [], "score": 80}),
        patch("agent.main.plan_project", return_value=None) as technical,
        patch("agent.main.plan_functional", return_value=None) as functional,
    ):
        main()

    technical.assert_not_called()
    functional.assert_not_called()
    assert "owner/repo: project.yaml is incomplete" in caplog.text
    assert "'purpose' is missing" in caplog.text
    assert "'users' is missing" in caplog.text
    assert "--mode onboarding" in caplog.text
    # The repair prompt goes to the log; stdout stays the JSON report score_summary parses.
    assert json.loads(capsys.readouterr().out) == {"findings": [], "score": 80}


def test_complete_project_card_proceeds_to_planning(tmp_path: Path) -> None:
    project_dir = tmp_path / "repo"
    project_dir.mkdir()
    (project_dir / "project.yaml").write_text(
        "name: repo\npurpose: Tracks deals\nusers: Shoppers\nstage: active\n",
        encoding="utf-8",
    )
    with (
        patch("sys.argv", [
            "autorefine", "--repo", "owner/repo", "--mode", "plan", "--workdir", str(tmp_path),
        ]),
        patch("agent.main.clone_repo", return_value=True),
        patch("agent.main.evaluate_project", return_value={"findings": [], "score": 80}),
        patch("agent.main.plan_project", return_value=None) as technical,
        patch("builtins.print"),
    ):
        main()

    technical.assert_called_once()
    assert technical.call_args.args[1].purpose == "Tracks deals"


def test_evaluate_project_adds_feature_suggestions_from_project_yaml(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "agent.main.run_quality_checks_with_coverage",
        lambda _p, _c, _r=None: ([], QualityCoverage()),
    )
    config = ProjectConfig(
        name="demo",
        purpose="Test",
        users="Devs",
        stage="active",
        goals=["Improve onboarding"],
        similar=["CompetitorX"],
        quality=[],
    )

    report = evaluate_project(tmp_path, config)

    suggestions = report["feature_suggestions"]
    assert len(suggestions) == 2
    assert "Improve onboarding" in suggestions[0]["title"]
    assert "CompetitorX" in suggestions[1]["title"]


def test_evaluate_project_returns_empty_feature_suggestions_without_inputs(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "agent.main.run_quality_checks_with_coverage",
        lambda _p, _c, _r=None: ([], QualityCoverage()),
    )
    config = ProjectConfig(
        name="demo",
        purpose="Test",
        users="Devs",
        stage="active",
        goals=[],
        similar=[],
        quality=[],
    )

    report = evaluate_project(tmp_path, config)

    assert report["feature_suggestions"] == []


@pytest.mark.parametrize(
    "repo",
    [
        "owner",
        "owner/repo/extra",
        "/repo",
        "owner/",
        "",
    ],
)
def test_main_rejects_malformed_repo(repo: str) -> None:
    with patch("sys.argv", ["autorefine", "--repo", repo]):
        with pytest.raises(SystemExit, match="2"):
            main()


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/owner/repo.git",
        "ssh://git@github.com/owner/repo.git",
        "git@github.com:owner/repo.git",
    ],
)
def test_main_evaluates_url_with_slug_identity(
    tmp_path: Path, project_config: ProjectConfig, url: str,
) -> None:
    with (
        patch("sys.argv", ["autorefine", "--repo", url, "--workdir", str(tmp_path)]),
        patch("agent.main.clone_repo", return_value=True) as clone,
        patch("agent.main.load_config", return_value=project_config),
        patch(
            "agent.main.evaluate_project", return_value={"findings": [], "score": 100},
        ) as evaluate,
    ):
        main()

    clone.assert_called_once_with(url, tmp_path / "repo")
    assert evaluate.call_args.args[0] == tmp_path / "repo"
    assert evaluate.call_args.args[2].slug == "owner/repo"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/owner",
        "https://github.com/owner/../repo.git",
        "https://github.com/owner/repo.git?x=1",
        "https://user@github.com/owner/repo.git",
        "https://example.com/owner/repo.git",
        "file:///tmp/repo",
        "https:/github.com",
    ],
)
def test_main_rejects_malformed_git_urls(url: str, capsys: pytest.CaptureFixture[str]) -> None:
    with patch("sys.argv", ["autorefine", "--repo", url]), pytest.raises(SystemExit, match="2"):
        main()
    assert "--repo" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["health-scan", "pr-cards", "dashboard"])
def test_main_rejects_url_for_non_checkout_modes(
    mode: str, capsys: pytest.CaptureFixture[str],
) -> None:
    with (
        patch("sys.argv", ["autorefine", "--repo", "https://github.com/owner/repo.git",
                           "--mode", mode]),
        pytest.raises(SystemExit, match="2"),
    ):
        main()
    assert "owner/name" in capsys.readouterr().err


def test_main_exits_when_no_repo_or_manifest_and_default_missing() -> None:
    with (
        patch("sys.argv", ["autorefine"]),
        patch("agent.main.MANIFEST_PATH", Path("/definitely/missing/workspace-manifest.json")),
    ):
        with pytest.raises(SystemExit, match="1"):
            main()


def test_main_onboarding_does_not_require_a_repo_or_manifest(tmp_path: Path) -> None:
    output = tmp_path / "onboarding.html"
    with (
        patch("sys.argv", ["autorefine", "--mode", "onboarding", "--output", str(output)]),
        patch("agent.main.MANIFEST_PATH", Path("/definitely/missing/workspace-manifest.json")),
        patch("agent.main.run_onboarding_mode") as onboarding,
    ):
        main()

    onboarding.assert_called_once_with(str(output))


def test_main_onboarding_uses_its_own_default_output() -> None:
    with (
        patch("sys.argv", ["autorefine", "--mode", "onboarding"]),
        patch("agent.main.run_onboarding_mode") as onboarding,
    ):
        main()

    onboarding.assert_called_once_with("onboarding.html")


def test_main_health_scan_short_circuits_per_repo_flow() -> None:
    with (
        patch("sys.argv", ["autorefine", "--repo", "owner/repo", "--mode", "health-scan"]),
        patch("agent.main.run_health_scan_mode") as mock_scan,
        patch("agent.main.clone_repo") as mock_clone,
    ):
        main()

    mock_scan.assert_called_once_with(["owner/repo"], assign_copilot=True, dry_run=False)
    mock_clone.assert_not_called()


def test_health_scan_passes_dry_run_to_side_effect_guard() -> None:
    with (
        patch(
            "sys.argv",
            ["autorefine", "--repo", "owner/repo", "--mode", "health-scan", "--dry-run"],
        ),
        patch("agent.main.run_health_scan_mode") as scan,
    ):
        main()

    scan.assert_called_once_with(["owner/repo"], assign_copilot=True, dry_run=True)


def test_main_plan_passes_model_to_plan_project(
    tmp_path: Path, project_config: ProjectConfig
) -> None:
    with (
        patch(
            "sys.argv",
            [
                "autorefine",
                "--repo",
                "owner/repo",
                "--mode",
                "plan",
                "--model",
                "gpt-6-luna",
                "--workdir",
                str(tmp_path),
            ],
        ),
        patch("agent.main.clone_repo", return_value=True),
        patch("agent.main.load_config", return_value=project_config),
        patch("agent.main.evaluate_project", return_value={"findings": [{"priority": "P1"}], "score": 90}),
        patch("agent.main.plan_project", return_value={"improvements": [], "score": 95}) as mock_plan,
        patch("builtins.print"),
    ):
        main()

    assert mock_plan.call_count == 1
    assert mock_plan.call_args.kwargs["model"] == "gpt-6-luna"


@pytest.mark.parametrize(
    ("deployment", "model_args", "expected"),
    [
        (None, [], "gpt-6-luna"),
        ("gpt-6-luna", [], "gpt-6-luna"),
        ("gpt-6-luna", ["--model", "gpt-6-luna"], "gpt-6-luna"),
    ],
)
def test_file_ideas_uses_same_model_for_both_planning_passes(
    tmp_path: Path,
    project_config: ProjectConfig,
    monkeypatch: pytest.MonkeyPatch,
    deployment: str | None,
    model_args: list[str],
    expected: str,
) -> None:
    monkeypatch.delenv("FOUNDRY_DEFAULT_DEPLOYMENT", raising=False)
    if deployment is not None:
        monkeypatch.setenv("FOUNDRY_DEFAULT_DEPLOYMENT", deployment)
    monkeypatch.setenv("AUTOREFINE_FUNCTIONAL_MODE", "propose")
    with (
        patch(
            "sys.argv",
            [
                "autorefine", "--repo", "owner/repo", "--mode", "file-ideas",
                "--workdir", str(tmp_path), *model_args,
            ],
        ),
        patch("agent.main.clone_repo", return_value=True),
        patch("agent.main.load_config", return_value=project_config),
        patch("agent.main.evaluate_project", return_value={"findings": [], "score": 100}),
        patch("agent.main.plan_project", return_value=None) as technical,
        patch("agent.main.plan_functional", return_value=None) as functional,
        patch("builtins.print"),
    ):
        main()

    technical.assert_called_once()
    functional.assert_called_once()
    assert technical.call_args.kwargs["model"] == expected
    assert functional.call_args.kwargs["model"] == expected


def test_main_refine_passes_model_to_plan_and_refine(
    tmp_path: Path, project_config: ProjectConfig
) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    with (
        patch(
            "sys.argv",
            [
                "autorefine",
                "--repo",
                "owner/repo",
                "--mode",
                "refine",
                "--model",
                "gpt-6-luna",
                "--workdir",
                str(tmp_path),
            ],
        ),
        patch("agent.main.clone_repo", return_value=True),
        patch("agent.main.load_config", return_value=project_config),
        patch("agent.main.evaluate_project", return_value={"findings": [{"priority": "P1"}], "score": 90}),
        patch("agent.main.plan_project", return_value=valid_plan()) as mock_plan,
        patch("agent.main.refine_project", return_value=False) as mock_refine,
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="yes"),
        patch("builtins.print"),
    ):
        main()

    assert mock_plan.call_args.kwargs["model"] == "gpt-6-luna"
    assert mock_refine.call_args.kwargs["model"] == "gpt-6-luna"


def test_plan_project_passes_model_to_create_agent(
    project_config: ProjectConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent import main as main_module

    fake_project = SimpleNamespace(agents=MagicMock())
    fake_client = object()
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://example.test")

    with (
        patch(
            "agent.foundry_agent.open_foundry_clients",
            return_value=(fake_project, fake_client),
        ) as mock_open,
        patch("agent.foundry_agent.create_agent", return_value="agent-1") as mock_create,
        patch("agent.foundry_agent.build_plan_task", return_value="plan-task"),
        patch(
            "agent.foundry_agent.run_agent", return_value={"score": 80, "improvements": []},
        ) as mock_run,
    ):
        result = main_module.plan_project(tmp_path, project_config, findings=[], model="gpt-6-luna")

    assert result == {"score": 80, "improvements": []}
    mock_open.assert_called_once_with("https://example.test")
    assert mock_create.call_args.args == (fake_project,)
    assert mock_create.call_args.kwargs["model"] == "gpt-6-luna"
    assert mock_run.call_args.args[:2] == (fake_client, "agent-1")
    assert fake_project.agents.mock_calls == []


def test_refine_project_passes_model_to_create_agent(
    project_config: ProjectConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent import main as main_module

    fake_project = SimpleNamespace(agents=MagicMock())
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://example.test")

    with (
        patch(
            "agent.foundry_agent.open_foundry_clients", return_value=(fake_project, object()),
        ),
        patch("agent.foundry_agent.create_agent", return_value="agent-2") as mock_create,
        patch("agent.foundry_agent.build_refine_task", return_value="refine-task"),
        patch("agent.foundry_agent.run_agent", return_value={"score": 99}),
        patch(
            "agent.foundry_agent._handle_run_tests",
            return_value='{"passed": true, "output": "1 passed"}',
        ),
        patch("agent.tools.github_tools.create_branch", return_value=True),
        patch(
            "subprocess.run",
            side_effect=[
                # Baseline snapshot taken before the agent runs (clean tree).
                SimpleNamespace(stdout="", returncode=0),
                SimpleNamespace(stdout=" M README.md\n", returncode=0),
                SimpleNamespace(stdout="", returncode=0),
            ],
        ),
        patch("agent.tools.github_tools.commit_and_push", return_value=True),
        patch("agent.tools.github_tools.create_pr", return_value=True),
    ):
        result = main_module.refine_project(
            tmp_path, project_config, {"improvements": [{"title": "x", "description": "y"}]}, "owner/repo", model="gpt-6-luna"
        )

    assert result is True
    assert mock_create.call_args.kwargs["model"] == "gpt-6-luna"
    assert mock_create.call_args.kwargs["mode"] == "refine"
    assert fake_project.agents.mock_calls == []
