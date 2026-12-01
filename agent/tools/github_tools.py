"""GitHub tools — clone repos, read files, create PRs."""

import logging
import re
import subprocess
from pathlib import Path

from agent.config import ProjectConfig

log = logging.getLogger(__name__)


def github_repo_slug(repo: str) -> str:
    """Validate a GitHub slug or clone URL and return its owner/name identity."""
    url = re.fullmatch(
        r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
        r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?",
        repo,
        flags=re.IGNORECASE,
    )
    slug = f"{url.group(1)}/{url.group(2)}" if url else repo
    parts = slug.split("/")
    if len(parts) != 2 or any(
        not re.fullmatch(r"[A-Za-z0-9_.-]+", part)
        or part in {".", ".."}
        or part.startswith("-")
        for part in parts
    ):
        raise ValueError("expected owner/name or a GitHub HTTPS/SSH clone URL")
    return slug


def clone_repo(repo: str, target_dir: Path) -> bool:
    """Clone or pull a GitHub repo from a slug or validated clone URL."""
    slug = github_repo_slug(repo)
    if target_dir.exists():
        if repo != slug:
            origin = subprocess.run(
                ["git", "config", "--get-all", "remote.origin.url"],
                cwd=str(target_dir),
                capture_output=True,
                text=True,
                timeout=120,
            )
            if origin.returncode != 0 or origin.stdout.strip() != repo:
                log.error(
                    "Existing checkout at %s does not have the requested origin URL; "
                    "choose another --workdir", target_dir,
                )
                return False
        result = subprocess.run(
            ["git", "pull", "--rebase", "origin"] if repo != slug else ["git", "pull", "--rebase"],
            cwd=str(target_dir),
            capture_output=True,
            text=True,
            timeout=120,
        )
        return result.returncode == 0

    command = (
        ["gh", "repo", "clone", repo, str(target_dir)]
        if repo == slug
        else ["git", "clone", "--", repo, str(target_dir)]
    )
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.returncode == 0


def read_project_yaml(project_dir: Path) -> ProjectConfig | None:
    """Read project.yaml from a project directory."""
    yaml_path = project_dir / "project.yaml"
    if not yaml_path.exists():
        return None

    try:
        return ProjectConfig.from_yaml(yaml_path)
    except Exception:
        log.exception("Failed to parse %s", yaml_path)
        return None


def read_file_safe(path: Path, max_lines: int = 200) -> str:
    """Read a file safely, returning empty string on failure."""
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        return "\n".join(lines[:max_lines])
    except OSError:
        return ""


def create_branch(project_dir: Path, branch_name: str) -> bool:
    """Create and switch to a new branch."""
    result = subprocess.run(
        ["git", "checkout", "-b", branch_name],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def commit_and_push(project_dir: Path, message: str, branch: str) -> bool:
    """Stage, commit, and push changes."""
    subprocess.run(["git", "add", "-A"], cwd=str(project_dir), capture_output=True)

    result = subprocess.run(
        ["git", "commit", "-m", message],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False

    result = subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode == 0


def create_pr(
    project_dir: Path,
    repo: str,
    title: str,
    body: str,
    branch: str,
    base: str,
) -> bool:
    """Create a pull request via gh CLI and enable auto-merge.

    *base* is deliberately required. Half the projects in this lab — including
    autoRefine itself — default to ``master``, so a ``"main"`` default would
    silently target a branch that does not exist. Callers must resolve the
    default branch and pass it.
    """
    result = subprocess.run(
        [
            "gh", "pr", "create",
            "--repo", repo,
            "--title", title,
            "--body", body,
            "--head", branch,
            "--base", base,
        ],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return False

    # Enable auto-merge (squash) so the PR merges when CI passes
    subprocess.run(
        [
            "gh", "pr", "merge",
            "--repo", repo,
            "--head", branch,
            "--squash",
            "--auto",
        ],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        timeout=15,
    )

    return True
