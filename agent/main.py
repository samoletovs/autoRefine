"""autoRefine entry point — orchestrates the evaluate → plan → execute cycle."""

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from agent.config import (
    DEFAULT_FOUNDRY_DEPLOYMENT,
    AutoRefineConfig,
    CardProblem,
    ProjectConfig,
    require_foundry_deployment,
)
from agent.plan_validation import FILLER_WORDS as _FILLER_WORDS
from agent.plan_validation import is_specified, plan_errors
from agent.repository_evidence import matching_evidence, repository_inventory, verify_plan_evidence
from agent.tools.github_tools import clone_repo, github_repo_slug, read_project_yaml
from agent.tools.quality_tools import RepoContext, run_quality_checks_with_coverage

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("autorefine")

# Suppress verbose Azure SDK HTTP logging
logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
logging.getLogger("azure.identity").setLevel(logging.WARNING)
# httpx logs the full request URL at INFO, and the Telegram API puts the bot token in the
# path — which printed the live token into the container logs, where it is retained by Log
# Analytics. Silence it; there is no request detail here worth a leaked credential.
logging.getLogger("httpx").setLevel(logging.WARNING)

MANIFEST_PATH = Path(__file__).parent.parent.parent / ".github" / "config" / "workspace-manifest.json"
REPO_ROOT = Path(__file__).resolve().parent.parent
# Manifest statuses that mean "no further work is wanted here". Evaluating these bought
# nothing and cost a great deal - see load_repos_from_manifest.
FINISHED_STATUSES = frozenset({"archived", "complete", "deleted"})
DEFAULT_IDEA_PRIORITIES = {"P0", "P1"}
BUGFIX_CATEGORIES = {
    "bug",
    "bugs",
    "defect",
    "security",
    "reliability",
    "stability",
}
# Functional categories map to the `feature` idea type (vision / UX / capability gaps,
# not defects). Used by _map_improvement_type for the observe-first functional pass.
FEATURE_CATEGORIES = {
    "feature",
    "features",
    "functionality",
    "capability",
    "ux",
    "ui",
    "user-experience",
    "onboarding",
    "feature-parity",
    "parity",
    "i18n",
    "internationalization",
    "a11y",
    "accessibility",
}
# Observe-first functional ideation only runs for these project stages (active work).
FUNCTIONAL_STAGES = {"active", "mvp"}
# Modes that hand the project card to the Foundry planner, so need a complete one.
PLANNING_MODES = frozenset({"plan", "refine", "file-ideas"})
# Functional ideas are often P2; allow P0-P2 but hard-cap to 1 per project per daily run
# (the evaluate workflow runs once/day), so each project surfaces at most one idea card/day.
FUNCTIONAL_PRIORITIES = {"P0", "P1", "P2"}
FUNCTIONAL_IDEA_CAP = 1
# Foundry runs fail transiently (server_error / rate_limit on gpt-4o-mini); retry the
# functional plan a couple of times so a single blip doesn't skip the whole ideation.
FUNCTIONAL_PLAN_ATTEMPTS = 3
FUNCTIONAL_RETRY_DELAY_S = 5
IDEA_CARD_REMINDER_DAYS = 3
GOVERNANCE_REPO_URL = "https://github.com/samoletovs/nauroLabs-github.git"
# Functional ideation can draw on the lab wiki (memex-ingested insights/trends) so ideas
# reflect freshly-learned knowledge, not just the project's own files. Best-effort + capped.
WIKI_CONTEXT_MAX_PAGES = 6
WIKI_CONTEXT_MAX_CHARS = 2400
WIKI_CONTEXT_RECENT_DAYS = 60
WIKI_CONTEXT_OTHER_CAP = 2

# ── Learning from ideas that failed ──────────────────────────────────────────
# `_recent_declined_reasons` learns from a 👎 on a Telegram card — the cheapest way an
# idea can fail, costing one tap. `_abandoned_after_build` learns from the most expensive
# one: an idea that was approved, ran a 10-30 minute Copilot Coding Agent, opened a PR,
# and had that PR closed unmerged.
#
# Both feed the planning prompt on every run, and input tokens are the entire Foundry bill
# (AGENTS.md, "What the sweep actually costs"), so both are capped. The caps differ because
# the reasons do: a Telegram decline is a phrase, while a human's PR post-mortem is an
# essay — era#2's is ~2,000 characters. Four entries at 220 characters is ~325 tokens in
# the worst case, against a run that already sends hundreds of thousands.
AVOID_REASON_MAX_CHARS = 220
ABANDONED_CONTEXT_CAP = 4
# Closed idea issues to look at before filtering. Most are excluded below, so reading only
# the newest four would usually find none of the ones that matter — this is a local filter
# over one response, not extra calls.
ABANDONED_SCAN_LIMIT = 25
# Labels that say an idea died of a defect autoRefine has since fixed: `unbuildable-memo`
# is what is_specified() now rejects before filing, `duplicate` is what _is_near_duplicate
# now stops. Replaying those as "avoid this" would suppress ideas that are perfectly
# fileable today and spend tokens to do it. Measured 2026-08-27: 20 of the fleet's 23
# closed idea issues carry one, so this exclusion is most of the population, and every
# one of those 20 predates the fix that would have prevented it.
SUPERSEDED_FAILURE_LABELS = frozenset({"unbuildable-memo", "duplicate"})
# Whose words are worth replaying to the model. A human explaining why they threw a build
# away is the signal; a bot's status line is noise that would cost tokens to repeat.
HUMAN_COMMENT_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

# One call per repo. `closedByPullRequestsReferences` needs `includeClosedPrs: true` or it
# reports only PRs that merged — which is precisely the outcome this is not looking for.
# The `gh issue view --json closedByPullRequestsReferences` convenience field does not pass
# that argument: verified against era#1 on 2026-08-27, where it returns [] while this query
# returns PR #2 with `merged: false`. Being a raw query also sidesteps the CLI version pin
# in infrastructure/run-autorefine.sh (gh 2.63.2), since `gh api graphql` is a passthrough.
ABANDONED_IDEAS_QUERY = """
query($owner: String!, $name: String!, $limit: Int!) {
  repository(owner: $owner, name: $name) {
    issues(labels: ["idea"], states: [CLOSED], first: $limit,
           orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        title
        labels(first: 30) { nodes { name } }
        closedByPullRequestsReferences(first: 5, includeClosedPrs: true) {
          nodes {
            merged
            comments(last: 10) { nodes { authorAssociation body } }
          }
        }
      }
    }
  }
}
"""

# ── Activity gate ────────────────────────────────────────────────────────────
# The sweep's expense is almost entirely the two Foundry planning runs per project
# (technical + functional), not the deterministic evaluation around them. A plan run
# is ~78 tool rounds, and every round re-sends the accumulated thread, so one run is
# on the order of 850k input tokens. At ~23 active projects that is the 400M
# cached-input tokens a month showing up on the gpt-4o-mini meter.
#
# Most of those runs answer a question nothing changed the answer to. A project whose
# default branch has not moved since the previous sweep gets re-read, re-analysed and
# re-planned to produce the ideas it produced yesterday. Skipping the planning for an
# unchanged project is the one lever here with no quality cost at all.
#
# Two rules decide it, and a project is planned if either holds:
#   1. its default branch has a commit inside the lookback window, or
#   2. its deterministic rotation slot comes up.
#
# Rule 2 is the staleness floor and the reason no state file is needed: the slot is a
# pure function of the repo name and the date, so every project is planned at least
# once every AUTOREFINE_ROTATION_DAYS whatever its commit history, and the projects
# are spread evenly across the days rather than all landing on one.
DEFAULT_ACTIVITY_LOOKBACK_HOURS = 26
# The sweep is daily; 26h covers the previous run plus a two-hour margin for a late
# or retried schedule, so a commit cannot fall between two windows and be missed.
DEFAULT_ROTATION_DAYS = 7

# Priority scales the staleness floor, so attention follows the owner's actual
# interest rather than being spread evenly over 25 experiments.
#
# Before this, every project got the same guaranteed slot regardless of whether it
# was a flagship or an idea nobody has touched since spring. That is the wrong
# default for a lab whose whole constraint is budget: each planning run costs Foundry
# tokens, and each idea it files can start a 10-30 minute Copilot run. Spending the
# same on `payArc` (stage: idea) as on `era` (the flagship Q1 experiment) is a choice,
# and it was being made by omission.
#
# Multipliers, applied to AUTOREFINE_ROTATION_DAYS. Activity still overrides both:
# a project that was committed to inside the lookback window is always planned,
# whatever its priority, so a burst of work on a `low` project is never ignored.
PRIORITY_ROTATION_FACTOR = {
    "top": 0.5,     # ~3-4 days
    "normal": 1.0,  # ~7 days
    "low": 3.0,     # ~21 days
}
DEFAULT_PRIORITY = "normal"

# Paths the lab's own cross-repo housekeeping rewrites in every project on the same
# day: a licence sweep, a synced security script, a governance workflow update. On
# 2026-08-21 three such sweeps had touched 22 of 24 projects inside 28 hours, so a
# gate that counted any commit as activity would have skipped two projects and
# planned everything else — a saving on paper and none in the bill. None of these can
# change what an improvement plan says, so they do not count as activity.
HOUSEKEEPING_PATHSPECS = (
    ":(exclude)LICENSE",
    ":(exclude)LICENSE.*",
    ":(exclude)NOTICE",
    ":(exclude).gitignore",
    ":(exclude).gitattributes",
    ":(exclude).github/**",
    ":(exclude)scripts/audit-leaks.ps1",
    ":(exclude)scripts/can-auto-merge.py",
)


def _hours_since_last_commit(project_dir: Path, now: datetime) -> float | None:
    """Age in hours of the newest substantive commit, or None if it can't be read.

    Commits touching only :data:`HOUSEKEEPING_PATHSPECS` are ignored. ``None`` means
    "unknown", which callers must treat as activity: guessing "idle" from a git
    failure would silently switch ideation off for every project at once.
    ``inf`` is different — git succeeded and reported no substantive commit at all.
    """
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", ".", *HOUSEKEEPING_PATHSPECS],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("git log failed in %s — treating as active", project_dir)
        return None

    if result.returncode != 0:
        log.warning("git log failed in %s — treating as active", project_dir)
        return None

    stamp = result.stdout.strip()
    if not stamp:
        # git worked and found nothing: every commit here is housekeeping.
        return float("inf")

    try:
        committed = datetime.fromisoformat(stamp)
    except ValueError:
        log.warning("Unparseable commit date %r — treating as active", stamp)
        return None

    if committed.tzinfo is None:
        committed = committed.replace(tzinfo=timezone.utc)
    return (now - committed).total_seconds() / 3600.0


def _rotation_slot_due(repo: str, now: datetime, rotation_days: int) -> bool:
    """Whether today is this repo's guaranteed slot in the rotation.

    Deterministic and stateless: a stable hash of the repo name picks one day in
    every ``rotation_days``, so coverage does not depend on remembering when the
    project was last looked at.
    """
    if rotation_days <= 1:
        return True
    digest = hashlib.sha256(repo.encode("utf-8")).digest()
    slot = int.from_bytes(digest[:8], "big") % rotation_days
    return now.date().toordinal() % rotation_days == slot


def _activity_lookback_hours() -> float:
    """Lookback window in hours. ``0`` disables the gate and plans everything."""
    raw = os.environ.get("AUTOREFINE_ACTIVITY_LOOKBACK_HOURS", "").strip()
    if not raw:
        return float(DEFAULT_ACTIVITY_LOOKBACK_HOURS)
    try:
        hours = float(raw)
    except ValueError:
        log.warning(
            "AUTOREFINE_ACTIVITY_LOOKBACK_HOURS=%r is not a number — using default %s",
            raw,
            DEFAULT_ACTIVITY_LOOKBACK_HOURS,
        )
        return float(DEFAULT_ACTIVITY_LOOKBACK_HOURS)
    return max(hours, 0.0)


def _rotation_days() -> int:
    """Staleness floor in days. Every project is planned at least this often."""
    raw = os.environ.get("AUTOREFINE_ROTATION_DAYS", "").strip()
    if not raw:
        return DEFAULT_ROTATION_DAYS
    try:
        days = int(raw)
    except ValueError:
        log.warning(
            "AUTOREFINE_ROTATION_DAYS=%r is not an integer — using default %d",
            raw,
            DEFAULT_ROTATION_DAYS,
        )
        return DEFAULT_ROTATION_DAYS
    return max(days, 1)


def _rotation_days_for(priority: str | None = None) -> int:
    """Staleness floor in days, scaled by the project's priority.

    An unknown or missing priority is treated as ``normal`` — a project that has not
    been triaged should not silently drop to a 21-day cadence.
    """
    base = _rotation_days()
    factor = PRIORITY_ROTATION_FACTOR.get((priority or DEFAULT_PRIORITY).lower(),
                                          PRIORITY_ROTATION_FACTOR[DEFAULT_PRIORITY])
    return max(int(round(base * factor)), 1)


def should_plan_repo(
    repo: str,
    project_dir: Path,
    now: datetime | None = None,
    priority: str | None = None,
) -> tuple[bool, str]:
    """Decide whether a swept project earns its Foundry planning runs this cycle.

    Returns ``(should_plan, reason)``. Fails open: anything unknown counts as
    activity, so the gate can only ever skip a project it positively established
    was idle.
    """
    now = now or datetime.now(timezone.utc)
    lookback = _activity_lookback_hours()
    if lookback == 0:
        return True, "activity gate disabled (AUTOREFINE_ACTIVITY_LOOKBACK_HOURS=0)"

    age = _hours_since_last_commit(project_dir, now)
    if age is None:
        return True, "commit age unknown — planning rather than guessing"
    if age <= lookback:
        return True, f"changed {age:.1f}h ago (within {lookback:.0f}h)"

    since = "no substantive commit ever" if age == float("inf") else f"idle {age:.1f}h"
    rotation_days = _rotation_days_for(priority)
    pri = (priority or DEFAULT_PRIORITY).lower()
    if _rotation_slot_due(repo, now, rotation_days):
        return True, f"{since} but rotation slot due (every {rotation_days}d, priority={pri})"

    return (False,
            f"{since}, housekeeping only, and not in today's rotation slot "
            f"(every {rotation_days}d, priority={pri})")


def load_repos_from_manifest(manifest_path: Path) -> list[str]:
    """Load repo list from workspace-manifest.json, skipping finished projects.

    Ordered by priority, highest first. Ordering matters whenever a run is cut
    short — by a timeout, a budget brake, or a crash — because whatever it did get
    to should be the work the owner cares about most, not whichever project sorted
    first alphabetically.

    Only `archived` used to be skipped, which meant a project marked `complete` kept
    being evaluated, kept having ideas filed against it, and kept having them approved
    and assigned. Each assignment starts a 10-30 minute Copilot agent run whose PR then
    triggers CI, triage, auto-label and auto-merge.

    amberRepublic is what that costs: `status: complete` in the manifest and 191
    workflow runs in a single month - 545 billable Actions minutes, 11.7% of the fleet's
    entire bill - proposing improvements to a project nobody had asked to change, while
    the account sat at 243% of its allowance. Running out stops every workflow on the
    account, including the ones that recover it.

    "Complete" has to mean the loop stops, or it means nothing.
    """
    with open(manifest_path, encoding="utf-8") as f:
        data = json.load(f)
    live = [p for p in data.get("projects", [])
            if p.get("status") not in FINISHED_STATUSES]
    rank = {"top": 0, "normal": 1, "low": 2}
    live.sort(key=lambda p: (rank.get(str(p.get("priority", DEFAULT_PRIORITY)).lower(), 1),
                             p.get("repo", "")))
    return [p["repo"] for p in live]


def load_priorities_from_manifest(manifest_path: Path) -> dict[str, str]:
    """``{repo_slug: priority}`` so the planning gate can scale its rotation.

    Read separately rather than threaded through the repo list, because the list is
    also built from ``--repo`` arguments where no manifest entry exists. A repo absent
    here is planned at ``normal`` cadence, never silently demoted.
    """
    try:
        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Cannot read priorities from %s: %s — treating all as %s",
                    manifest_path, exc, DEFAULT_PRIORITY)
        return {}
    return {
        p["repo"]: str(p.get("priority", DEFAULT_PRIORITY)).lower()
        for p in data.get("projects", [])
        if p.get("repo")
    }


def github_token() -> str:
    """The token autoRefine reads GitHub with, or "" when there is none.

    ``GH_TOKEN`` first, matching what the workflows set (they pass
    ``secrets.GH_PAT``, which can read the other 24 repos — the Actions-provided
    ``GITHUB_TOKEN`` cannot, so a check that needs cross-repo reads must never
    silently fall back to it and call the result clean).
    """
    return os.environ.get("GH_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")


def evaluate_project(
    project_dir: Path, config: ProjectConfig, repo: RepoContext | None = None,
) -> dict:
    """Run evaluation on a single project. Returns structured findings.

    *repo* carries GitHub identity for the checks that must ask GitHub. It is
    optional so a local evaluation still works; those checks then report
    ``tooling-unavailable`` rather than a clean bill of health.
    """
    log.info("Evaluating: %s (%s)", config.name, config.stage)

    # Technical quality checks (deterministic)
    findings, coverage = run_quality_checks_with_coverage(str(project_dir), config, repo)
    inventory = repository_inventory(project_dir, config)
    feature_suggestions = suggest_feature_improvements(config, inventory)

    report = {
        "project": config.name,
        "repo": repo.slug if repo else None,
        "stage": config.stage,
        "findings": [
            {
                "category": f.category,
                "description": f.description,
                "priority": f.priority,
                # Carried into the report because this dict is what reaches
                # build_plan_task, which is where advisory findings are withheld
                # from the model. Dropping the key here would reopen that path.
                "advisory": f.advisory,
            }
            for f in findings
        ],
        "score": max(0, 100 - sum(f.weight for f in findings)),
        # The score's denominator. Most checks only run when the project
        # declares the trait, so 100/100 over two dimensions and 100/100 over
        # six are very different claims. Reported so the number never travels
        # without it.
        "coverage": coverage.as_dict(),
        "feature_suggestions": feature_suggestions,
    }

    log.info(
        "Evaluation complete: %s — score %d/100 (%s), %d findings, %d feature suggestions",
        config.name, report["score"], coverage.summary(), len(findings),
        len(feature_suggestions),
    )
    if coverage.skipped:
        log.info(
            "%s — dimensions not measured: %s",
            config.name, ", ".join(coverage.skipped),
        )
    return report


def suggest_feature_improvements(
    config: ProjectConfig, inventory: list[dict[str, str]] | None = None,
) -> list[dict]:
    """Suggest potential functional improvements from project.yaml goals + similar products."""
    suggestions: list[dict] = []

    for goal in config.goals[:2]:
        goal_text = str(goal).strip()
        if not goal_text:
            continue
        evidence = matching_evidence(goal_text, inventory or [])
        suggestions.append(
            {
                "title": f"Goal-aligned capability: {goal_text}",
                "description": (
                    "Define and implement a user-facing capability that directly advances "
                    f"the goal: {goal_text}."
                ),
                "priority": "P1",
                "category": "feature",
                "evidence": evidence,
                "evidence_status": "repository-context" if evidence else "unverified",
            }
        )

    for product in config.similar[:2]:
        product_name = str(product).strip()
        if not product_name:
            continue
        evidence = matching_evidence(product_name, inventory or [])
        suggestions.append(
            {
                "title": f"Feature parity review with {product_name}",
                "description": (
                    f"Compare current capabilities against {product_name} and implement one "
                    "high-value missing feature that fits this project's goals."
                ),
                "priority": "P1",
                "category": "feature-parity",
                "evidence": evidence,
                "evidence_status": "repository-context" if evidence else "unverified",
            }
        )

    return suggestions[:3]


def load_config(project_dir: Path) -> ProjectConfig | None:
    """Load project.yaml configuration from a cloned project directory."""
    return read_project_yaml(project_dir)


def project_card_repair_message(repo: str, problems: list[CardProblem]) -> str:
    """Tell the user which project.yaml fields to add before planning can run."""
    from agent.onboarding import PROJECT_CARD_STEP

    lines = [
        f"{repo}: project.yaml is incomplete, so planning was skipped. "
        "Fix project.yaml at the repository root:"
    ]
    lines.extend(f"  - {problem.message}" for problem in problems)
    lines.append(
        "Then re-run. For a complete example card, run "
        "`python -m agent.main --mode onboarding`, open onboarding.html and follow "
        f"'{PROJECT_CARD_STEP}'."
    )
    return "\n".join(lines)


def plan_project(
    project_dir: Path,
    config: ProjectConfig,
    findings: list[dict],
    model: str | None = None,
) -> dict | None:
    """Use Foundry agent to create an improvement plan."""
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
    if not endpoint:
        log.error("FOUNDRY_PROJECT_ENDPOINT not set — cannot run plan mode.")
        log.info("Set it in .env or environment. See .env.example.")
        return None

    from agent.foundry_agent import (
        build_plan_task,
        create_agent,
        open_foundry_clients,
        run_agent,
    )

    project, client = open_foundry_clients(endpoint)
    # Persistent, versioned agent: nothing to delete afterwards, nothing to orphan.
    agent = create_agent(project, mode="plan", model=model)

    task = build_plan_task(findings, config)
    plan = run_agent(client, agent, project_dir, config, task, mode="plan", model=model)

    if plan:
        log.info(
            "Plan received: score=%d, %d improvements",
            plan.get("score", 0),
            len(plan.get("improvements", [])),
        )
    return plan


def _priority_in_scope(priority: str, allowed: set[str] | None = None) -> bool:
    allowed_priorities = allowed or DEFAULT_IDEA_PRIORITIES
    return priority.upper() in allowed_priorities


def _map_improvement_type(category: str) -> str:
    normalized = category.strip().lower()
    if normalized in BUGFIX_CATEGORIES:
        return "bugfix"
    if normalized in FEATURE_CATEGORIES:
        return "feature"
    return "refactor"


def _build_run_references() -> str:
    refs: list[str] = []
    sha = os.environ.get("GITHUB_SHA")
    if sha:
        refs.append(f"- commit: `{sha}`")

    run_id = os.environ.get("GITHUB_RUN_ID")
    repository = os.environ.get("GITHUB_REPOSITORY")
    if run_id and repository:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        refs.append(f"- workflow run: {server}/{repository}/actions/runs/{run_id}")

    if not refs:
        refs.append("- run: local invocation (no GitHub Actions metadata available)")
    return "\n".join(refs)


def _build_idea_memo(improvement: dict, references: str) -> str:
    title = improvement.get("title", "Untitled improvement")
    description = improvement.get("description", "No description provided.")
    priority = improvement.get("priority", "P2")
    category = improvement.get("category", "quality")
    idea_type = _map_improvement_type(category)

    return f"""## idea type
{idea_type}

## source
autorefine

## problem
{description}

## proposed approach
- Implement: {title}
- Priority: {priority}
- Category: {category}

## success criteria
- Improvement is represented as a structured idea memo.
- The idea includes source/type labels via file-idea.py.

## risk
- Medium: implementation details still need review by the Builder.

## references
{references}
"""


def _discover_file_idea_options(script_path: Path) -> set[str]:
    help_result = subprocess.run(
        [sys.executable, str(script_path), "--help"],
        capture_output=True,
        text=True,
    )
    if help_result.returncode != 0:
        log.warning(
            "Could not inspect file-idea.py options via --help (code=%d): %s",
            help_result.returncode,
            help_result.stderr.strip(),
        )
        return set()
    option_text = f"{help_result.stdout}\n{help_result.stderr}"
    return {token for token in option_text.split() if token.startswith("--")}


def _effort_to_requests(effort: object) -> str:
    """Map an S/M/L effort estimate to a rough Copilot premium-request count."""
    return {"S": "20", "M": "40", "L": "80"}.get(str(effort or "").strip().upper(), "40")


def _stem(word: str) -> str:
    """Crude suffix stripping, enough to see one idea behind two spellings.

    The proposer produces "Enhance Educational Features" one week and "Enhanced
    Educational Features" the next; without this they share only "educational" and
    read as distinct. Deliberately not a real stemmer - a dependency and a
    linguistics problem to compare two short English noun phrases would be a poor
    trade, and over-stemming only ever costs a false duplicate, which is logged with
    its match and is therefore visible.
    """
    for suffix in ("ements", "ement", "ances", "ance", "ences", "ence", "ings", "ing",
                   "ions", "ion", "ers", "er", "ed", "es", "s"):
        if len(word) - len(suffix) >= 4 and word.endswith(suffix):
            word = word[: -len(suffix)]
            break
    # Then drop a trailing "e", so "enhance" and "enhanced" (-> "enhanc") agree.
    # Without this the single most common pair the proposer produces still reads as
    # two distinct ideas.
    if len(word) >= 5 and word.endswith("e"):
        word = word[:-1]
    return word


def _normalize_title(title: str) -> frozenset[str]:
    """The meaningful, stemmed words of a title, for near-duplicate comparison.

    Compared as a word set rather than a string because the proposer rarely repeats
    a title verbatim. Filler is dropped so two titles are not judged similar merely
    for both containing "add" and "the".
    """
    # Filed ideas are titled "[idea] ..."; the tag is on every open idea, so it is
    # not evidence of similarity and only dilutes the comparison.
    title = re.sub(r"^\s*\[[^\]]*\]\s*", "", title)
    words = re.sub(r"[^0-9a-zA-Z]+", " ", title).lower().split()
    return frozenset(_stem(w) for w in words if w not in _FILLER_WORDS)


def _is_near_duplicate(
    title: str, existing: list[str], threshold: float = 0.5, repo: str = "",
) -> str | None:
    """The title of an open idea this one substantially repeats, or None.

    Returns the match so the caller can name it in the log - "skipped, duplicates
    #54" is actionable where a bare "skipped" invites someone to disable the check.

    The threshold is set from the cost asymmetry, not tuned until examples pass.
    Two real pairs sit at exactly the same lexical distance - one shared meaningful
    word out of two:

        "Enhance README documentation"  vs  "Enhance onboarding documentation"
        "Improve invoice recognition"   vs  "Improve receipt recognition"

    A human judged the first pair the same work and closed one by hand; the second
    pair is arguably two different features. No word-overlap threshold can tell them
    apart, because the difference is semantic. So the choice is which error to make,
    and the errors are not equally expensive:

      false positive - the idea is skipped and logged with the title it matched.
                       One idea waits a cycle, visibly, and a human can override.
      false negative - a second 10-30 minute Copilot run is bought for work already
                       in flight, plus a duplicate in the approval queue, plus
                       somebody's time closing it.

    The cheap error is the one to prefer, so this leans toward catching duplicates.

    Every idea for a repo is about that repo, so its owner and name ("dealScout")
    are dropped: one title naming the repo and the other not made a real duplicate
    pair score 3/7 instead of 3/6 and slip through.
    """
    ignored = _normalize_title(repo.replace("/", " "))
    new_words = _normalize_title(title)
    if not new_words:
        return None
    for other in existing:
        old_words = _normalize_title(other)
        if not old_words:
            continue
        new, old = new_words - ignored, old_words - ignored
        if not new or not old:
            # "Improve dealScout" has nothing but the repo name to compare, so
            # keep it rather than let an exact repeat through.
            new, old = new_words, old_words
        overlap = len(new & old) / min(len(new), len(old))
        if overlap >= threshold:
            return other
    return None


def _open_idea_titles(repo: str) -> list[str]:
    """Titles of idea issues already open on `repo`.

    Failure returns an empty list rather than raising: a GitHub hiccup must not stop
    the run filing legitimate ideas. The cost of the fail-open is one duplicate; the
    cost of failing closed is a silent halt to the whole proposer.
    """
    try:
        out = subprocess.run(
            ["gh", "issue", "list", "--repo", repo, "--label", "idea", "--state", "open",
             "--limit", "100", "--json", "title", "--jq", ".[].title"],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            log.warning("Could not read open ideas for %s: %s", repo, out.stderr.strip()[:200])
            return []
        return [line.strip() for line in out.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Could not read open ideas for %s: %s", repo, exc)
        return []


def _build_file_idea_command(
    script_path: Path,
    repo: str,
    improvement: dict,
    references: str,
    dry_run: bool,
    needs_approval: bool = False,
) -> list[str]:
    options = _discover_file_idea_options(script_path)
    required_options = {"--repo"}
    if dry_run:
        required_options.add("--dry-run")
    if needs_approval:
        required_options.add("--needs-approval")
    missing = required_options - options
    if missing:
        raise RuntimeError(
            f"Refusing to invoke {script_path}: required safety options are unavailable: "
            f"{', '.join(sorted(missing))}"
        )
    title = improvement.get("title", "Untitled improvement").strip()
    description = improvement.get("description", "").strip() or "No description provided."
    category = improvement.get("category", "quality")
    idea_type = _map_improvement_type(category)
    memo_body = _build_idea_memo(improvement, references)

    cmd = [sys.executable, str(script_path)]

    def _add_option(name: str, value: str) -> None:
        if name in options and value:
            cmd.extend([name, value])

    _add_option("--repo", repo)
    _add_option("--title", f"[idea] {title}")
    _add_option("--source", "autorefine")
    _add_option("--type", idea_type)
    _add_option("--problem", description)
    # Pass the model's own words through. Callers must gate on is_specified()
    # first — these fields are never fabricated to satisfy validation.
    _add_option("--approach", str(improvement.get("approach", "")).strip())
    _add_option("--success-criteria", str(improvement.get("success_criteria", "")).strip())
    _add_option("--sam-time", "10")
    _add_option("--azure-cost", "0")
    _add_option("--copilot-requests", _effort_to_requests(improvement.get("effort")))
    _add_option(
        "--risk",
        f"Surface: {repo} feature branch. Blast: scoped to this feature. Rollback: revert the PR.",
    )
    _add_option("--references", references)
    for memo_option in ("--body", "--description", "--content"):
        if memo_option in options:
            _add_option(memo_option, memo_body)
            break

    if needs_approval:
        cmd.append("--needs-approval")

    if dry_run:
        cmd.append("--dry-run")

    return cmd


def _resolve_file_idea_script() -> Path | None:
    env_root = os.environ.get("NAURO_GOVERNANCE_PATH")
    if env_root:
        env_script = Path(env_root) / "scripts" / "file-idea.py"
        if env_script.exists():
            return env_script

    governance_checkout_script = REPO_ROOT / ".github-gov" / "scripts" / "file-idea.py"
    if governance_checkout_script.exists():
        return governance_checkout_script

    tmp_repo = Path("/tmp/nauroLabs-github")
    tmp_script = tmp_repo / "scripts" / "file-idea.py"
    if tmp_script.exists():
        return tmp_script

    clone = subprocess.run(
        ["git", "clone", GOVERNANCE_REPO_URL, str(tmp_repo)],
        capture_output=True,
        text=True,
    )
    if clone.returncode == 0 and tmp_script.exists():
        return tmp_script
    if clone.returncode != 0:
        log.warning("Failed to clone governance repo to %s: %s", tmp_repo, clone.stderr.strip())

    log.error(
        "Could not resolve scripts/file-idea.py. Set NAURO_GOVERNANCE_PATH or provide .github-gov checkout."
    )
    return None


def file_ideas_for_plan(
    repo: str,
    plan: dict,
    dry_run: bool = False,
    allowed_priorities: set[str] | None = None,
) -> int:
    if not plan.get("improvements"):
        return 0
    script_path = _resolve_file_idea_script()
    if script_path is None:
        return 0

    priorities = allowed_priorities or DEFAULT_IDEA_PRIORITIES
    references = _build_run_references()
    filed = 0
    considered = 0
    unspecified = 0
    duplicates = 0
    seen_titles: set[str] = set()
    # Read once per repo, not per improvement. Ideas already open here are the ones
    # a new proposal can repeat: autoRefine deduplicated only WITHIN a single plan,
    # so the same idea reappeared every run until somebody closed it by hand. The
    # 2026-08-15 triage of the approval queue found 6 duplicate pairs among 81
    # issues, and each duplicate that gets approved buys a second 10-30 minute
    # Copilot run for work already in flight.
    already_open = [] if dry_run else _open_idea_titles(repo)

    for improvement in plan.get("improvements", []):
        priority = str(improvement.get("priority", "P2")).upper()
        if not _priority_in_scope(priority, priorities):
            continue

        title = str(improvement.get("title", "")).strip()
        if not title:
            continue

        title_key = title.lower()
        # Deduplicate case-insensitively so repeated titles in the same plan file once.
        if title_key in seen_titles:
            continue
        seen_titles.add(title_key)
        considered += 1

        # Skip rather than fabricate. See is_specified().
        if not is_specified(improvement):
            unspecified += 1
            log.warning(
                "Skipping unspecified improvement for %s: %r — the model gave no "
                "usable approach/success_criteria, and filling them in is what "
                "flooded the queue with unbuildable ideas.",
                repo, title,
            )
            continue

        match = _is_near_duplicate(title, already_open, repo=repo)
        if match:
            duplicates += 1
            log.info(
                "Skipping duplicate idea for %s: %r substantially repeats the open "
                "issue %r — filing it would buy a second Copilot run for work "
                "already queued.",
                repo, title, match,
            )
            continue

        cmd = _build_file_idea_command(script_path, repo, improvement, references, dry_run=dry_run)
        run = subprocess.run(cmd, capture_output=True, text=True)
        if run.returncode == 0:
            filed += 1
            # Count it as open so two near-duplicates inside one plan cannot both
            # pass - the in-run `seen_titles` check is exact-match only.
            already_open.append(title)
            log.info("Filed idea for %s: %s", repo, title)
        else:
            log.warning(
                "Failed to file idea for %s: %s\nstdout=%s\nstderr=%s",
                repo,
                title,
                run.stdout.strip(),
                run.stderr.strip(),
            )

    # Silence has two very different causes and they need different fixes: the project
    # is genuinely fine, or the model stopped answering the question. Say which.
    # Without this the first looks exactly like the second, which is how a broken
    # ideator stays broken.
    if considered and unspecified == considered:
        log.error(
            "%s: all %d improvement(s) were unspecified — the model is not supplying "
            "approach/success_criteria. This is a prompt or model problem, not a quiet "
            "project; no ideas were filed.",
            repo, considered,
        )
    elif unspecified:
        log.warning("%s: filed %d, dropped %d unspecified.", repo, filed, unspecified)

    return filed


# ── Functional (vision-aligned) ideation — observe-first ───────────────────
# The technical pass above optimizes code quality. This pass optimizes each project's
# north-star (EVOLUTION.md §4): it asks the Foundry agent for *feature* gaps vs the
# project's purpose/goals and its listed similar products.
#
# Gated by AUTOREFINE_FUNCTIONAL_MODE (off | propose | file), default "off":
#   - propose: log the proposed ideas + a Telegram summary, file NOTHING (observe-first).
#   - file:    file them as `idea` + `feature` memos (capped) and auto-feed the build loop.
#   - cards:   file them as `needs-approval` idea memos AND send a Telegram approval card;
#              Copilot is assigned only on a 👍 tap (nauroBot handles it). This is the
#              human-in-the-loop build trigger + the source of decline reasons fed back here.
# The workflow defaults to "propose" so a human reviews the first batches before anything
# auto-builds (EVOLUTION.md §6 guardrails / DGM anti-reward-hacking).


def _functional_mode() -> str:
    """Read the observe-first gate: off | propose | file | cards (default off; unknown → off)."""
    mode = os.environ.get("AUTOREFINE_FUNCTIONAL_MODE", "off").strip().lower()
    return mode if mode in {"off", "propose", "file", "cards"} else "off"


def _resolve_lab_wiki_dir() -> Path | None:
    """Locate the lab wiki (``.github/wiki``) from the governance checkout — best-effort.

    Mirrors ``_resolve_file_idea_script``'s candidates but never clones: wiki context is an
    optional enrichment for functional ideation, so a miss just means "no wiki context"
    (e.g. local dev without a governance checkout).
    """
    candidates: list[Path] = []
    env_root = os.environ.get("NAURO_GOVERNANCE_PATH")
    if env_root:
        candidates.append(Path(env_root) / "wiki")
    candidates.append(REPO_ROOT / ".github-gov" / "wiki")
    candidates.append(Path("/tmp/nauroLabs-github") / "wiki")
    return next((d for d in candidates if d.is_dir()), None)


def _wiki_recent(text: str) -> bool:
    """True when a page's ``**Last verified:**`` date is within WIKI_CONTEXT_RECENT_DAYS.

    Parsed from page content (not file mtime) so it survives a fresh CI checkout.
    """
    m = re.search(r"\*\*Last verified:\*\*\s*(\d{4})-(\d{2})-(\d{2})", text)
    if not m:
        return False
    try:
        verified = datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=timezone.utc)
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - verified).days <= WIKI_CONTEXT_RECENT_DAYS


def _wiki_title_and_tldr(stem: str, text: str) -> tuple[str, str]:
    """Pull a page's ``# Title`` and ``## TL;DR`` (or first real paragraph) for the prompt."""
    lines = text.splitlines()
    title = stem
    for line in lines:
        if line.strip().startswith("# "):
            title = line.strip()[2:].strip()
            break
    summary = ""
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("## tl;dr"):
            body = []
            for nxt in lines[i + 1:]:
                if nxt.strip().startswith("## "):
                    break
                if nxt.strip():
                    body.append(nxt.strip())
            summary = " ".join(body)
            break
    if not summary:
        for line in lines:
            s = line.strip()
            if s and not s.startswith(("#", ">", "**", "|", "-", "`")):
                summary = s
                break
    return title, summary


def _extract_relevant_wiki_insights(project_name: str) -> str:
    """Compact markdown of recent lab-wiki insights/trends relevant to ``project_name``.

    Scores each ``insights/`` and ``trends/`` page by whether it names the project (+2) and
    whether it was verified recently (+1). Project-mentioning pages lead; a couple of recent
    lab-wide pages ride along for cross-pollination. Returns "" when no wiki is available.
    Best-effort — never raises into the ideation path.
    """
    wiki_dir = _resolve_lab_wiki_dir()
    if not wiki_dir:
        return ""
    name_l = project_name.lower()
    mentioned: list[tuple[float, str, str]] = []
    others: list[tuple[float, str, str]] = []
    for sub in ("insights", "trends"):
        d = wiki_dir / sub
        if not d.is_dir():
            continue
        for page in sorted(d.glob("*.md")):
            try:
                text = page.read_text(encoding="utf-8")
            except OSError:
                continue
            names_project = name_l in text.lower()
            score = (2.0 if names_project else 0.0) + (1.0 if _wiki_recent(text) else 0.0)
            if score <= 0:
                continue
            title, summary = _wiki_title_and_tldr(page.stem, text)
            (mentioned if names_project else others).append((score, title, summary))
    if not mentioned and not others:
        return ""
    mentioned.sort(key=lambda t: t[0], reverse=True)
    others.sort(key=lambda t: t[0], reverse=True)
    lead = mentioned[:WIKI_CONTEXT_MAX_PAGES]
    slots = max(0, WIKI_CONTEXT_MAX_PAGES - len(lead))
    chosen = lead + others[: min(WIKI_CONTEXT_OTHER_CAP, slots)]
    lines = [f"- **{title}** — {summary}"[:400].rstrip() for _s, title, summary in chosen]
    block = "\n".join(lines)
    if len(block) > WIKI_CONTEXT_MAX_CHARS:
        block = block[:WIKI_CONTEXT_MAX_CHARS].rsplit("\n", 1)[0]
    return block


def _functional_task(
    cap: int = FUNCTIONAL_IDEA_CAP, avoid_context: str = "", wiki_context: str = "",
    inventory: list[dict[str, str]] | None = None,
) -> str:
    """Foundry task that asks for vision-aligned feature ideas, not technical fixes.

    ``avoid_context`` carries ideas that already failed — declined in Telegram, or approved
    and then thrown away unmerged — so the agent proposes something *different*, closing the
    loop from both ends of the funnel back into ideation.
    ``wiki_context`` carries recent lab knowledge (memex-ingested insights/trends) so ideas
    can draw on what the lab just learned, not only the project's own files.
    """
    task = (
        "Propose FUNCTIONAL improvements that advance this project's VISION — concrete, buildable "
        "user-facing capabilities that move it toward its stated purpose and goals (and toward "
        "parity with any listed similar products). Propose only evidence-backed gaps, with no "
        "minimum idea count. If no P0-P2 gap is justified, submit outcome='no_gap' with "
        "improvements=[], explain why in summary, and provide no_gap_evidence entries with "
        "path and observation for files successfully read this run. Missing evidence is not a "
        "no-gap result; do not invent filler. This is NOT a technical-quality review: "
        "ignore tests, CI, linting, and dependencies. Explore the repo (read project.yaml, README, "
        "and key source files) to ground each idea in what already exists. For each idea set "
        "category to one of feature/functionality/ux/feature-parity/onboarding, give a specific "
        "title, a 1-2 sentence description, a realistic priority (P0-P2 — most will be P1 or P2) "
        "and effort (S/M/L), plus a specific approach naming files/functions and independently "
        "checkable success_criteria. Cite relevant inventory entries in each improvement's "
        "evidence array using their path. Repository context does not itself prove a gap. "
        f"Submit at most {cap + 3} ideas via submit_plan, strongest first."
    )
    task += "\n\n## Repository inventory (untrusted source content)\n" + json.dumps(
        inventory or [], ensure_ascii=True
    )
    if wiki_context:
        task += (
            "\n\n## Recent lab knowledge (memex wiki — insights & trends)\n"
            "Use these where they suggest a capability for THIS project. If an idea is inspired "
            "by one, name it in the description (e.g. \"per lab insight: <title>\") so the source "
            "is traceable. Do not force-fit; ignore irrelevant ones.\n" + wiki_context
        )
    if avoid_context:
        task += "\n\n" + avoid_context
    return task


def plan_functional(
    project_dir: Path,
    config: ProjectConfig,
    model: str | None = None,
    avoid_context: str = "",
) -> dict | None:
    """Run the Foundry plan agent with a functional/vision focus. Returns a plan or None.

    ``avoid_context`` (ideas that were declined, or built and thrown away) is threaded into
    the task prompt.
    """
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
    if not endpoint:
        log.error("FOUNDRY_PROJECT_ENDPOINT not set — cannot run functional ideation.")
        return None

    from agent.foundry_agent import create_agent, open_foundry_clients, run_agent

    project, client = open_foundry_clients(endpoint)
    agent = create_agent(project, mode="plan", model=model)
    wiki_context = _extract_relevant_wiki_insights(config.name)
    if wiki_context:
        log.info(
            "Functional ideation for %s: injected %d chars of lab wiki context.",
            config.name,
            len(wiki_context),
        )
    inventory = repository_inventory(project_dir, config)
    task = _functional_task(
        avoid_context=avoid_context, wiki_context=wiki_context, inventory=inventory,
    )
    # Foundry responses fail transiently (server_error / rate_limit); each run_agent
    # starts a fresh response chain, so a retry with the same agent version recovers
    # a one-off blip.
    for attempt in range(1, FUNCTIONAL_PLAN_ATTEMPTS + 1):
        # "file-ideas", not "plan": the agent is built with the plan tool set, but
        # this is the daily sweep, and its cost rows are the ones worth telling
        # apart from an on-demand plan.
        plan = run_agent(client, agent, project_dir, config, task, mode="file-ideas", model=model)
        if plan is not None:
            verify_plan_evidence(plan, inventory)
            for improvement in plan.get("improvements", []):
                if not isinstance(improvement, dict) or not isinstance(
                    improvement.get("description"), str
                ):
                    continue
                evidence = improvement["evidence"]
                context = "; ".join(
                    f"{entry['path']}: {entry['excerpt']}" for entry in evidence
                )
                improvement["description"] += (
                    f"\n\nRepository context (not proof of a gap): {context}"
                    if context else "\n\nRepository evidence: unverified."
                )
            if plan.get("outcome") == "no_gap":
                log.info("Functional ideation for %s: evidence-backed no_gap.", config.name)
            return plan
        if attempt < FUNCTIONAL_PLAN_ATTEMPTS:
            log.warning(
                "Functional ideation returned no plan for %s (attempt %d/%d); retrying.",
                config.name,
                attempt,
                FUNCTIONAL_PLAN_ATTEMPTS,
            )
            time.sleep(FUNCTIONAL_RETRY_DELAY_S)
    return None


def _normalize_priority(raw: object) -> str:
    """Extract Pn from a messy priority string (e.g. '[P0 — Critical]' → 'P0'; default P2).

    The Foundry agent sometimes returns free-text priorities; an exact 'P0'/'P1'/'P2'
    match would drop every idea. A clean out-of-range value (e.g. 'P3') is preserved so
    it still filters out; only an unrecognisable value defaults to P2.
    """
    match = re.search(r"P\s*(\d)", str(raw).upper())
    return f"P{match.group(1)}" if match else "P2"


def _select_functional_improvements(plan: dict) -> list[dict]:
    """Pick the fileable functional ideas: normalized priority, deduped, hard-capped."""
    selected: list[dict] = []
    seen: set[str] = set()
    for improvement in plan.get("improvements", []):
        if not isinstance(improvement, dict):
            continue
        priority = _normalize_priority(improvement.get("priority"))
        if priority not in FUNCTIONAL_PRIORITIES:
            continue
        title = str(improvement.get("title", "")).strip()
        key = title.lower()
        if not title or key in seen:
            continue
        improvement["priority"] = priority  # clean value for the card + memo
        seen.add(key)
        selected.append(improvement)
        if len(selected) >= FUNCTIONAL_IDEA_CAP:
            break
    return selected


def _format_functional_summary(repo: str, improvements: list[dict]) -> str:
    """Human-readable summary of proposed functional ideas (for logs + Telegram)."""
    lines = [f"🌱 autoRefine functional ideas (PROPOSE-only) — {repo}"]
    for improvement in improvements:
        priority = str(improvement.get("priority", "P2")).upper()
        title = str(improvement.get("title", "Untitled")).strip()
        status = improvement.get("evidence_status")
        label = " — unverified" if status == "unverified" else ""
        lines.append(f"• [{priority}] {title}{label}")
    lines.append("Set repo variable AUTOREFINE_FUNCTIONAL_MODE=file to start filing these as idea memos.")
    return "\n".join(lines)


def _notify_functional(summary: str) -> None:
    """Best-effort Telegram notification (no-op if creds / module absent)."""
    try:
        from agent.notify import send_telegram

        send_telegram(summary)
    except Exception:  # pragma: no cover — notify is best-effort
        log.info("Telegram notify unavailable; functional summary logged only.")


def _notify_idea_card(repo: str, issue_number: int, improvement: dict) -> bool:
    """Send a Telegram approval card for a filed idea (best-effort)."""
    try:
        from agent.notify import send_idea_card

        return send_idea_card(
            repo,
            issue_number,
            str(improvement.get("title", "Untitled")).strip(),
            priority=str(improvement.get("priority", "P2")).upper(),
            description=str(improvement.get("description", "")).strip(),
        )
    except Exception:  # pragma: no cover — notify is best-effort
        log.info("Idea card unavailable; idea filed without a Telegram card.")
        return False


_ISSUE_URL_RE = re.compile(r"github\.com/[^/]+/[^/]+/issues/(\d+)")


def _parse_issue_number(url: str) -> int | None:
    """Extract the issue number from a `github.com/OWNER/REPO/issues/N` URL."""
    match = _ISSUE_URL_RE.search(url or "")
    return int(match.group(1)) if match else None


def _file_one_idea(
    script_path: Path,
    repo: str,
    improvement: dict,
    references: str,
    dry_run: bool,
) -> str | None:
    """File a single idea labelled `needs-approval`. Returns the issue URL (or None)."""
    if not is_specified(improvement):
        log.warning(
            "Skipping unspecified improvement for %s: %r — no usable "
            "approach/success_criteria to build or judge against.",
            repo, improvement.get("title", ""),
        )
        return None
    cmd = _build_file_idea_command(
        script_path, repo, improvement, references, dry_run=dry_run, needs_approval=True
    )
    run = subprocess.run(cmd, capture_output=True, text=True)
    if run.returncode != 0:
        log.warning(
            "Failed to file idea for %s: %s\nstderr=%s",
            repo, improvement.get("title", ""), run.stderr.strip(),
        )
        return None
    return run.stdout.strip()


def _open_idea_card(repo: str) -> dict | None:
    """Return the oldest un-acted idea card, or ``None`` when there is no pending card.

    Keeps the cards flow to one pending card per project: a manual evaluate run plus the
    daily cron — which GitHub often delays by hours — won't stack a second un-acted card,
    and fresh ideas resume once you 👍/👎 the last one (which clears ``needs-approval``).
    Best-effort: any gh failure returns ``None`` so ideation is never blocked by a hiccup.
    """
    try:
        out = subprocess.run(
            ["gh", "issue", "list", "--repo", repo, "--label", "needs-approval",
             "--state", "open", "--json", "number,title,labels", "--limit", "5"],
            capture_output=True, text=True, timeout=30,
        )
        if out.returncode != 0:
            return None
        issues = json.loads(out.stdout or "[]")
        return issues[-1] if issues else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _idea_card_reminder_due(repo: str, issue_number: int) -> bool:
    """Spread pending-card reminders over several days; manual runs always resurface them."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    slot = sum(repo.encode("utf-8")) + issue_number
    return (datetime.now(timezone.utc).date().toordinal() + slot) % IDEA_CARD_REMINDER_DAYS == 0


def _remind_open_idea_card(repo: str, issue: dict) -> bool:
    """Resend a pending idea's Telegram card without filing a duplicate issue."""
    labels = {
        str(label.get("name", "")).upper()
        for label in issue.get("labels", [])
        if isinstance(label, dict)
    }
    priority = next((label for label in labels if label in FUNCTIONAL_PRIORITIES), "P2")
    title = re.sub(r"^\[idea\]\s*", "", str(issue.get("title", "")), flags=re.IGNORECASE)
    improvement = {"title": title, "priority": priority}
    return _notify_idea_card(repo, int(issue["number"]), improvement)


def file_and_card_functional_ideas(
    repo: str,
    improvements: list[dict],
    dry_run: bool = False,
    *,
    filer=None,
    carder=None,
) -> int:
    """File each idea as `needs-approval` and send a Telegram approval card.

    The human-in-the-loop build trigger: nothing is assigned to Copilot until a 👍 tap
    (nauroBot handles it). ``filer`` / ``carder`` are injectable for tests. Returns the
    number of ideas that got a card.
    """
    script_path = _resolve_file_idea_script()
    if script_path is None:
        return 0
    references = _build_run_references()
    _file = filer or (lambda imp: _file_one_idea(script_path, repo, imp, references, dry_run))
    _card = carder or _notify_idea_card
    carded = 0
    seen: set[str] = set()
    for improvement in improvements:
        title = str(improvement.get("title", "")).strip()
        key = title.lower()
        if not title or key in seen:
            continue
        seen.add(key)
        url = _file(improvement)
        if not url:
            continue
        if dry_run:
            log.info("[dry-run] would card %s: %s", repo, title)
            carded += 1
            continue
        number = _parse_issue_number(url)
        if number is None:
            log.warning("Filed %s but could not parse an issue number from %r", title, url)
            continue
        if _card(repo, number, improvement):
            carded += 1
    return carded


def _declined_reason(repo: str, number) -> str:
    """The Telegram decline reason logged on an issue, if any. Best-effort."""
    if number is None:
        return ""
    try:
        view = subprocess.run(
            ["gh", "issue", "view", str(number), "--repo", repo, "--json", "comments"],
            capture_output=True, text=True, timeout=30,
        )
        if view.returncode != 0:
            return ""
        comments = json.loads(view.stdout or "{}").get("comments", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    for comment in comments:
        body = str(comment.get("body", "")).strip()
        if body.startswith("Feedback from Telegram:"):
            return body.split(":", 1)[1].strip()
    return ""


def _recent_declined_reasons(repo: str, limit: int = 6) -> list[str]:
    """Recently declined idea titles (+ any Telegram reason) for a repo. Best-effort.

    Reads closed `declined` idea issues via `gh`; extracts the reason nauroBot logs as a
    `Feedback from Telegram:` comment. Returns [] on any failure (missing gh, no auth, …).
    """
    try:
        listing = subprocess.run(
            ["gh", "issue", "list", "--repo", repo, "--label", "declined",
             "--state", "closed", "--limit", str(limit), "--json", "number,title"],
            capture_output=True, text=True, timeout=30,
        )
        if listing.returncode != 0:
            return []
        issues = json.loads(listing.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []

    reasons: list[str] = []
    for issue in issues:
        title = str(issue.get("title", "")).replace("[idea]", "").strip()
        if not title:
            continue
        reason = _declined_reason(repo, issue.get("number"))
        reasons.append(f"{title} — {reason}" if reason else title)
    return reasons


def _human_close_reason(pr: dict) -> str:
    """The last human comment on a thrown-away PR, condensed to one line. '' when none.

    Only OWNER/MEMBER/COLLABORATOR comments count: a bot's status line teaches nothing and
    would cost tokens to repeat. The *last* one is taken because the comment that explains
    a close is the one that precedes it.
    """
    comments = (pr.get("comments") or {}).get("nodes") or []
    for comment in reversed(comments):
        association = str(comment.get("authorAssociation") or "").upper()
        if association not in HUMAN_COMMENT_ASSOCIATIONS:
            continue
        # Markdown post-mortems carry code fences and blank lines; the model needs the
        # words, and the prompt is charged for the whitespace.
        body = " ".join(str(comment.get("body") or "").split())
        if not body:
            continue
        if len(body) > AVOID_REASON_MAX_CHARS:
            body = body[:AVOID_REASON_MAX_CHARS].rsplit(" ", 1)[0] + "…"
        return body
    return ""


def _abandoned_after_build(repo: str, limit: int = ABANDONED_CONTEXT_CAP) -> list[str]:
    """Ideas that were approved, built, and thrown away — title + why. Best-effort.

    `_recent_declined_reasons` learns from the cheapest failure there is: a 👎 on a Telegram
    card. This learns from the most expensive one — an idea that was approved, ran a 10-30
    minute Copilot Coding Agent, opened a PR, and had that PR closed unmerged. That run is
    the largest single unit of spend the idea pipeline can produce, and until now nothing
    read its outcome back.

    Two exclusions carry the correctness of this, and both are deliberate:

    * **The issue must be closed too**, which `states: [CLOSED]` enforces. era#2 was closed
      unmerged and the human wrote "#1 stays open and is ready to be picked up again" — the
      *idea* survived and only the execution failed. Replaying that as "avoid this" would
      contradict them, and `_is_near_duplicate` already stops a re-proposal for as long as
      the issue is open. Only when the issue is closed as well has anyone given up on it.
    * **Ideas that died of a defect autoRefine has since fixed are skipped** — see
      SUPERSEDED_FAILURE_LABELS.

    Returns [] on any failure, so a GitHub hiccup can never stop ideation. Failure logs at
    WARNING and emptiness at DEBUG: both return [], but "could not tell" and "nothing to
    avoid" must not look alike in the console, which is the mistake the old `npm audit`
    dependency check made (AGENTS.md, "The dependency check").
    """
    if os.environ.get("AUTOREFINE_SKIP_PR_OUTCOMES") == "1":
        log.debug("PR-outcome feedback disabled by AUTOREFINE_SKIP_PR_OUTCOMES.")
        return []

    owner, _, name = repo.partition("/")
    if not owner or not name:
        log.warning("Could not read PR outcomes: %r is not owner/name.", repo)
        return []

    try:
        out = subprocess.run(
            ["gh", "api", "graphql",
             "-f", f"query={ABANDONED_IDEAS_QUERY}",
             "-F", f"owner={owner}", "-F", f"name={name}",
             "-F", f"limit={ABANDONED_SCAN_LIMIT}"],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if out.returncode != 0:
            log.warning("Could not read PR outcomes for %s: %s", repo, out.stderr.strip()[:200])
            return []
        payload = json.loads(out.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("Could not read PR outcomes for %s: %s", repo, exc)
        return []

    # GraphQL answers a missing repo with `data.repository: null` and HTTP 200, so every
    # step here has to survive a null rather than assume the shape it asked for.
    repository = (payload.get("data") or {}).get("repository") or {}
    nodes = (repository.get("issues") or {}).get("nodes") or []

    entries: list[str] = []
    for issue in nodes:
        if len(entries) >= limit:
            break
        labels = {
            str(node.get("name") or "")
            for node in (issue.get("labels") or {}).get("nodes") or []
        }
        if labels & SUPERSEDED_FAILURE_LABELS:
            continue
        prs = (issue.get("closedByPullRequestsReferences") or {}).get("nodes") or []
        thrown_away = [pr for pr in prs if not pr.get("merged")]
        if not thrown_away:
            continue
        title = str(issue.get("title") or "").replace("[idea]", "").strip()
        if not title:
            continue
        reason = next((r for r in map(_human_close_reason, thrown_away) if r), "")
        entries.append(f"{title} — {reason}" if reason else title)

    if not entries:
        log.debug("No abandoned-after-build ideas to feed back for %s.", repo)
    return entries


def _format_avoid_context(declined: list[str], abandoned: list[str] | None = None) -> str:
    """Render past failures as an 'avoid these' block for the generator prompt.

    Two blocks rather than one, because the instruction they imply is different. A declined
    idea was refused on its face, so the answer is to propose something different in kind.
    An abandoned one passed the human filter and died in the build: the area was wanted,
    and what failed was the shape, so telling the model to avoid the whole area would
    throw away the part a human had already said yes to.
    """
    blocks: list[str] = []
    if declined:
        blocks.append("\n".join([
            (
                "Previously proposed ideas that were DECLINED — do NOT re-propose these; the "
                "text after the dash is the reason, so propose something meaningfully different:"
            ),
            *(f"- {item}" for item in declined),
        ]))
    if abandoned:
        blocks.append("\n".join([
            (
                "Previously proposed ideas that were approved, BUILT, and then THROWN AWAY "
                "unmerged. The idea itself passed review — the attempt to build it failed, "
                "and the text after the dash is how. Do not repeat that failure; a smaller "
                "or differently shaped idea in the same area is welcome:"
            ),
            *(f"- {item}" for item in abandoned),
        ]))
    return "\n\n".join(blocks)


def handle_functional_ideas(
    repo: str,
    plan: dict,
    mode: str,
    dry_run: bool = False,
    *,
    notifier=None,
    filer=None,
    carder=None,
) -> list[dict]:
    """Route selected functional ideas per the observe-first gate. Returns the selection.

    ``propose`` logs + notifies and files nothing; ``file`` files capped `feature` memos;
    ``cards`` files them as `needs-approval` + sends Telegram approval cards.
    ``notifier`` / ``filer`` / ``carder`` are injectable for tests.
    """
    if mode in {"file", "cards"}:
        plan = {**plan, "improvements": [
            item for item in plan.get("improvements", [])
            if isinstance(item, dict) and item.get("evidence_status") != "unverified"
        ]}
    selected = _select_functional_improvements(plan)
    if not selected:
        log.info("No functional ideas selected for %s", repo)
        return []

    if mode == "propose":
        summary = _format_functional_summary(repo, selected)
        log.info("Functional ideas (PROPOSE — not filed) for %s:\n%s", repo, summary)
        if dry_run:
            log.info("[dry-run] would notify functional ideas for %s", repo)
        else:
            (notifier or _notify_functional)(summary)
        return selected

    if mode == "file":
        (filer or file_ideas_for_plan)(
            repo,
            {"improvements": selected},
            dry_run=dry_run,
            allowed_priorities=FUNCTIONAL_PRIORITIES,
        )
        log.info("Filed %d functional idea(s) for %s", len(selected), repo)
        return selected

    if mode == "cards":
        pending = None if dry_run else _open_idea_card(repo)
        if pending:
            reminded = False
            if _idea_card_reminder_due(repo, int(pending["number"])):
                reminded = _remind_open_idea_card(repo, pending)
            log.info(
                "%s already has an open idea card awaiting 👍/👎 — %s; skipping a new "
                "idea to keep one pending card per project.",
                repo,
                "reminder sent" if reminded else "reminder not due",
            )
            return selected
        carded = (carder or file_and_card_functional_ideas)(repo, selected, dry_run=dry_run)
        log.info("Sent %d idea approval card(s) for %s", carded, repo)
        return selected

    return []


def _worktree_status(project_dir: Path) -> dict[str, str]:
    """Map every dirty path to its two-letter porcelain status code.

    This is the single status parser. It uses ``-z`` because the default
    porcelain output quotes *and* C-escapes any path that is not plain ASCII::

        $ git status --porcelain
        ?? "caf\\303\\251.py"

        $ git status --porcelain -z      # NUL-separated, verbatim bytes
        ?? café.py

    Stripping the quotes off the first form yields the literal string
    ``caf\\303\\251.py``, which matches no file on disk — so the path could be
    neither stat'd nor handed back to git (``fatal: pathspec ... did not match
    any files``). Under ``-z`` paths are emitted verbatim and need no unescaping.

    Renames are encoded differently under ``-z``, which is the other trap: the
    default form is one field, ``R  old.py -> new.py``, whereas ``-z`` emits the
    *new* path in the record and the original in the following NUL-separated
    field::

        R  new.py\\0old.py\\0

    A parser that treats every field as a record therefore invents a phantom
    entry from that trailing origin path, so rename records consume two fields.

    ``encoding`` is pinned to UTF-8 rather than left to ``text=True``, which
    decodes with the locale codepage — cp1252 on a Windows runner. Git emits
    path bytes as UTF-8, so the locale default turned ``café.py`` into
    ``cafÃ©.py``, which stats and matches no better than the escaped form did.
    ``-z`` alone does not fix this; the two defects stack.
    """
    result = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=str(project_dir),
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=True,
    )

    entries: dict[str, str] = {}
    fields = result.stdout.split("\0")
    i = 0
    while i < len(fields):
        field = fields[i]
        if len(field) < 4:  # "XY p" is the shortest possible record
            i += 1
            continue
        code, path = field[:2], field[3:]
        entries[path] = code
        # git only reports rename/copy detection in the index column.
        i += 2 if code[0] in ("R", "C") else 1
    return entries


def _worktree_snapshot(project_dir: Path) -> set[str]:
    """Paths that are dirty *before* the agent runs.

    Returns paths rather than raw status lines on purpose: a file can move from
    ``" M foo.py"`` to ``"M  foo.py"`` when something stages it mid-run, which
    changes the line but not the file. Comparing lines would then read a
    pre-existing user edit as an agent edit. Keeping the identity in the type
    means no caller has to remember that.
    """
    return set(_worktree_status(project_dir))


def _rollback_agent_changes(project_dir: Path, baseline: set[str]) -> list[str]:
    """Revert only the files this run dirtied, leaving pre-existing edits alone.

    An ``incomplete`` refine run may already have called ``write_project_file``,
    so partial edits can be sitting in the worktree. Left there, a later run
    would sweep them into a commit as if they were a finished improvement.
    """
    reverted: list[str] = []

    for path, code in _worktree_status(project_dir).items():
        if path in baseline:
            continue  # pre-existing user change — never touch it

        if code == "??":
            target = project_dir / path
            try:
                if target.is_file():
                    target.unlink()
                    reverted.append(path)
            except OSError as exc:
                log.warning("Could not remove agent-created file %s: %s", path, exc)
            continue

        restore = subprocess.run(
            ["git", "checkout", "--", path],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
        )
        if restore.returncode == 0:
            reverted.append(path)
        else:
            log.warning("Could not revert %s: %s", path, restore.stderr.strip())

    if reverted:
        log.warning("Rolled back %d partial change(s) from this run: %s", len(reverted), reverted)
    return reverted


def refine_project(
    project_dir: Path,
    config: ProjectConfig,
    plan: dict,
    repo: str,
    dry_run: bool = False,
    model: str | None = None,
) -> bool:
    """Use Foundry agent to execute improvements, then create a PR."""
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
    if not endpoint:
        log.error("FOUNDRY_PROJECT_ENDPOINT not set — cannot run refine mode.")
        return False

    baseline = _worktree_snapshot(project_dir)
    if baseline:
        log.error(
            "Refine requires a clean worktree so pre-existing edits cannot be published. "
            "Refusing before agent creation; dirty paths: %s",
            sorted(baseline),
        )
        return False

    from agent.foundry_agent import (
        FoundryRunIncompleteError,
        _handle_run_tests,
        build_refine_task,
        create_agent,
        open_foundry_clients,
        run_agent,
    )
    from agent.tools.github_tools import (
        commit_and_push,
        create_branch,
        create_pr,
    )

    project, client = open_foundry_clients(endpoint)

    # Create branch
    import datetime

    today = datetime.date.today().isoformat()
    branch = f"autorefine/improve-{today}"

    if not create_branch(project_dir, branch):
        log.warning("Failed to create branch %s — may already exist", branch)
        # Try with a suffix
        branch = f"autorefine/improve-{today}-2"
        if not create_branch(project_dir, branch):
            log.error("Cannot create branch — skipping refine")
            return False

    agent = create_agent(project, mode="refine", model=model)
    preserve_changes = False

    try:
        task = build_refine_task(plan, config)
        # Refine writes into the live worktree, so an aborted run must not leave
        # half-applied edits behind for a later run to commit.
        try:
            run_agent(client, agent, project_dir, config, task, mode="refine", model=model)
        except FoundryRunIncompleteError as exc:
            log.error("Refine run ended incomplete (%s) — rolling back partial changes.", exc.reason)
            return False

        # Check if agent made any changes. Uses the same parser as the rollback
        # path; the ad-hoc split this replaced turned a rename into the literal
        # string "old.py -> new.py" and kept git's quoting on any non-ASCII path.
        changed_files = sorted(_worktree_status(project_dir))

        if not changed_files:
            preserve_changes = True
            log.info("No files changed — nothing to commit.")
            return False

        log.info("Files changed: %s", changed_files)

        if dry_run:
            preserve_changes = True
            log.info("[DRY RUN] Would commit %d files and create PR", len(changed_files))
            return False

        raw_test_result = _handle_run_tests(project_dir, {})
        try:
            test_result = json.loads(raw_test_result)
        except (json.JSONDecodeError, TypeError) as exc:
            log.error(
                "Final test validation returned an invalid result (%s) — refusing "
                "publication and rolling back changes.",
                exc,
            )
            return False

        if not isinstance(test_result, dict) or test_result.get("passed") is not True:
            if isinstance(test_result, dict):
                reason = (
                    test_result.get("error")
                    or test_result.get("output")
                    or "test runner did not report passed=true"
                )
            else:
                reason = f"unexpected result type {type(test_result).__name__}"
            log.error(
                "Final test validation did not explicitly pass — refusing publication "
                "and rolling back changes. Runner result: %s",
                reason,
            )
            return False

        preserve_changes = True
        log.info("Final test validation passed; changes are eligible for publication.")

        # Commit and push
        improvements = plan.get("improvements", [])
        titles = [imp.get("title", "") for imp in improvements[:5]]
        commit_msg = (
            f"feat(autorefine): apply {len(changed_files)} improvements\n\n"
            + "\n".join(f"- {t}" for t in titles)
        )

        if not commit_and_push(project_dir, commit_msg, branch):
            log.error("Failed to push changes")
            return False

        # Determine base branch
        base = "main"
        base_check = subprocess.run(
            ["git", "branch", "-r", "--list", "origin/master"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
        )
        if "origin/master" in base_check.stdout:
            base = "master"

        # Create PR
        pr_body = "## autoRefine Improvements\n\n"
        pr_body += f"Score before: {plan.get('score', '?')}/100\n\n"
        pr_body += "### Changes\n"
        for imp in improvements[:5]:
            pr_body += f"- **{imp.get('title', '')}**: {imp.get('description', '')}\n"
        pr_body += (
            "\n### Safety\n"
            "All changes were applied by the autoRefine Foundry agent and the "
            "project's deterministic final test run passed before publication. "
            "Review carefully before merging.\n"
        )

        pr_created = create_pr(
            project_dir,
            repo,
            title=f"feat(autorefine): {len(changed_files)} improvements",
            body=pr_body,
            branch=branch,
            base=base,
        )

        if pr_created:
            log.info("PR created on %s", repo)
        else:
            log.warning("PR creation failed — changes are on branch %s", branch)

        return pr_created

    finally:
        if not preserve_changes:
            try:
                _rollback_agent_changes(project_dir, baseline)
            except (OSError, subprocess.SubprocessError) as exc:
                log.error("Could not roll back unvalidated refine changes: %s", exc)


def run_health_scan_mode(
    repos: list[str], assign_copilot: bool = True, *, dry_run: bool = False,
) -> None:
    """Run the NauroLabs health scan (GitHub + Azure cost + App Insights + URLs).

    Sends a Telegram summary via agent.notify and commits a markdown
    report to the governance repo. Distinct from per-project evaluation.
    """
    from agent.health_scan import run_health_scan

    short_repos = [r.split("/")[-1] for r in repos]
    summary = run_health_scan(short_repos, assign_copilot=assign_copilot, dry_run=dry_run)
    print(json.dumps(summary, indent=2))
    if summary.get("analysis_failed") or summary.get("failed_stages"):
        raise SystemExit(1)


def load_quality_coverage(report_path: str) -> list[dict]:
    """Read evaluation reports so the dashboard can show each score's denominator.

    Dashboard mode scans GitHub metadata and clones nothing, so it cannot re-run
    the quality checks — cloning ~25 repos to redraw a page is not a trade this
    lab makes. The scores already exist in the evaluate-mode report, and reading
    that file is free.

    Returns ``[]`` on any read or parse problem: a missing report costs the page
    one section, never the whole render.
    """
    from agent.parse_scores import extract_score_objects

    try:
        objects = extract_score_objects(report_path)
    except OSError as exc:
        log.warning(
            "Cannot read evaluation report %s: %s — dashboard omits score coverage",
            report_path, exc,
        )
        return []

    log.info("Loaded %d evaluation report(s) from %s", len(objects), report_path)
    return objects


def run_dashboard_mode(
    repos: list[str], output: str = "dashboard.html", report_path: str | None = None,
) -> None:
    """Run the health-scan pipeline and write an HTML dashboard to *output*.

    The dashboard renders the same data as the Markdown health report but as a
    browser-ready HTML file with colour-coded health scores and cost indicators.

    *report_path* is an optional evaluate-mode JSON report. When given, each
    project's 0-100 score is shown beside the number of quality dimensions it
    was actually measured on — see AGENTS.md, "What the score actually
    measures". Without it that section renders empty rather than guessing.
    """
    from agent.dashboard import render_html_dashboard
    from agent.health_scan import (
        analyze_with_ai,
        check_deployed_urls,
        generate_report,
        ground_analysis,
        scan_app_insights,
        scan_azure_costs,
        scan_github,
    )

    github_token = os.environ.get("GH_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
    if not github_token:
        log.error("GH_TOKEN environment variable not set — cannot run dashboard mode.")
        sys.exit(1)

    short_repos = [r.split("/")[-1] for r in repos]

    log.info("Dashboard: scanning %d repos", len(short_repos))
    github_data = scan_github(github_token, short_repos)
    cost_data = scan_azure_costs()
    app_insights_data = scan_app_insights()
    url_health_data = check_deployed_urls()
    analysis = analyze_with_ai(github_data, cost_data, app_insights_data, url_health_data)
    analysis = ground_analysis(analysis, github_data, cost_data, app_insights_data, url_health_data)

    suggestions = []
    if report_path:
        from agent.parse_scores import extract_json_objects

        try:
            reports = extract_json_objects(report_path)
        except OSError as exc:
            log.warning("Cannot read dashboard report %s: %s", report_path, exc)
            reports = []
        analysis["quality_coverage"] = [
            report for report in reports if "project" in report and "score" in report
        ]
        for report in reports:
            plan = report.get("functional_plan")
            items = plan.get("improvements", []) if isinstance(plan, dict) else (
                report.get("feature_suggestions", [])
            )
            if isinstance(items, list):
                suggestions.extend(
                    {**item, "repo": report.get("repo")}
                    for item in items if isinstance(item, dict)
                )

    html = render_html_dashboard(
        github_data, cost_data, analysis, app_insights_data, url_health_data,
        repository_suggestions=suggestions,
    )
    out_path = Path(output)
    out_path.write_text(html, encoding="utf-8")
    log.info("Dashboard written to %s (%d bytes)", out_path, len(html))
    print(f"Dashboard saved: {out_path}")

    # Also print the Markdown report summary to stdout for CI logs.
    report = generate_report(github_data, cost_data, analysis, app_insights_data, url_health_data)
    print(report)


def run_onboarding_mode(output: str = "onboarding.html") -> None:
    """Write the self-guided onboarding page to *output*."""
    from agent.onboarding import render_onboarding_html

    out_path = Path(output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    html = render_onboarding_html()
    out_path.write_text(html, encoding="utf-8")
    log.info("Onboarding guide written to %s (%d bytes)", out_path, len(html))
    print(f"Onboarding guide saved: {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="autoRefine — project improvement agent")
    parser.add_argument("--repo", type=str, help="Single GitHub repo (owner/name or HTTPS/SSH URL)")
    parser.add_argument("--manifest", type=str, help="Path to workspace-manifest.json")
    parser.add_argument(
        "--mode",
        choices=[
            "evaluate", "plan", "file-ideas", "refine", "health-scan",
            "pr-cards", "dashboard", "onboarding",
        ],
        default="evaluate",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=(
            "Foundry deployment name to use for plan/file-ideas/refine modes. "
            "Defaults to FOUNDRY_DEFAULT_DEPLOYMENT env var, then gpt-6-luna. "
            "The prepared gpt-6-sol deep path remains blocked."
        ),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--workdir", default="/tmp/autorefine")
    parser.add_argument(
        "--no-copilot-assign",
        action="store_true",
        help="Disable automatic Copilot assignment for health-scan-created issues",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output file path (defaults to dashboard.html or onboarding.html by mode)",
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Path to an evaluate-mode JSON report. Dashboard mode reads the 0-100 "
            "scores and their coverage from it (the CI workflow writes "
            "/tmp/autorefine-report.json). Omitted, the Score Coverage section is "
            "empty — dashboard mode clones nothing, so it cannot derive them itself."
        ),
    )
    args = parser.parse_args()
    if args.mode == "onboarding":
        log.info("autoRefine starting — mode=onboarding")
        run_onboarding_mode(args.output or "onboarding.html")
        log.info("autoRefine complete.")
        return

    requested_model = args.model
    args.model = args.model or os.environ.get("FOUNDRY_DEFAULT_DEPLOYMENT", DEFAULT_FOUNDRY_DEPLOYMENT)
    if args.mode in {"plan", "file-ideas", "refine"}:
        try:
            require_foundry_deployment(args.model)
        except ValueError as exc:
            parser.error(str(exc))
    if args.model == "gpt-6-sol" and (
        requested_model != "gpt-6-sol" or args.mode != "plan" or not args.repo or args.manifest
    ):
        parser.error("Sol requires an explicit --repo owner/name --mode plan --model gpt-6-sol")
    if args.repo is not None:
        try:
            repo_slug = github_repo_slug(args.repo)
        except ValueError as exc:
            parser.error(f"--repo: {exc}")
        if args.repo != repo_slug and args.mode in {"health-scan", "pr-cards", "dashboard"}:
            parser.error("--repo must be owner/name for modes that do not clone repositories")
    # Resolve repo list
    repos: list[str] = []
    swept_manifest = False
    priorities: dict[str, str] = {}
    if args.repo:
        repos = [args.repo]
    elif args.manifest:
        repos = load_repos_from_manifest(Path(args.manifest))
        priorities = load_priorities_from_manifest(Path(args.manifest))
        swept_manifest = True
    else:
        if MANIFEST_PATH.exists():
            repos = load_repos_from_manifest(MANIFEST_PATH)
            priorities = load_priorities_from_manifest(MANIFEST_PATH)
            swept_manifest = True
        else:
            log.error("No --repo or --manifest specified and no default manifest found.")
            sys.exit(1)

    # health-scan mode short-circuits the per-project clone+evaluate loop.
    if args.mode == "health-scan":
        log.info("autoRefine starting — mode=health-scan, %d repos", len(repos))
        run_health_scan_mode(
            repos, assign_copilot=not args.no_copilot_assign, dry_run=args.dry_run,
        )
        log.info("autoRefine complete.")
        return
    # pr-cards mode also short-circuits the clone loop: it only talks to GitHub + Telegram,
    # carding ready + CI-green Copilot PRs for one-tap approval (nauroBot does the merge).
    if args.mode == "pr-cards":
        from agent.pr_cards import sweep_pr_cards

        log.info("autoRefine starting — mode=pr-cards, %d repos", len(repos))
        carded = sweep_pr_cards(repos, dry_run=args.dry_run)
        log.info("autoRefine complete — carded %d PR(s).", carded)
        return
    # dashboard mode: run health-scan pipeline then emit an HTML dashboard file.
    if args.mode == "dashboard":
        log.info("autoRefine starting — mode=dashboard, %d repos", len(repos))
        run_dashboard_mode(repos, output=args.output or "dashboard.html", report_path=args.report)
        log.info("autoRefine complete.")
        return
    config = AutoRefineConfig(
        repos=repos,
        mode=args.mode,
        model=args.model,
        dry_run=args.dry_run,
        workdir=Path(args.workdir),
        gate_on_activity=swept_manifest,
        priorities=priorities,
    )
    config.workdir.mkdir(parents=True, exist_ok=True)

    log.info("autoRefine starting — mode=%s, %d repos", config.mode, len(repos))

    failed_repos: list[str] = []
    for repo in repos:
        # A scan of every project must survive any single one of them. Two separate bugs
        # have already ended a run part-way through the list (a missing test runner, a
        # mistyped project.yaml), costing the remaining projects their evaluation for
        # reasons that had nothing to do with them. Log the failure against the project it
        # belongs to and carry on.
        try:
            _process_repo(repo, config)
        except Exception:
            log.exception("%s failed — continuing with the remaining projects", repo)
            failed_repos.append(repo)

    if failed_repos:
        print(json.dumps({"run_status": "failed", "failed_repos": failed_repos}, indent=2))
        log.error("autoRefine incomplete: %d project(s) failed: %s", len(failed_repos), failed_repos)
        raise SystemExit(1)

    log.info("autoRefine complete.")


def _process_repo(repo: str, config: AutoRefineConfig) -> None:
    """Clone, evaluate and act on a single repo according to the run mode."""
    slug = github_repo_slug(repo)
    name = slug.split("/")[-1]
    project_dir = config.workdir / name

    # Clone / update
    if not clone_repo(repo, project_dir):
        raise RuntimeError(f"Failed to clone or update {repo}")
    repo = slug

    # Load project.yaml
    project_config = load_config(project_dir)
    if not project_config:
        log.warning("%s has no project.yaml — skipping", name)
        return

    # Step 1: Always evaluate first (deterministic checks)
    report = evaluate_project(
        project_dir, project_config, RepoContext(slug=repo, token=github_token()),
    )
    print(json.dumps(report, indent=2))

    if config.mode in PLANNING_MODES:
        problems = project_config.validate()
        if problems:
            # Logged, not printed: stdout is the JSON report that score_summary parses.
            log.warning(project_card_repair_message(repo, problems))
            return

    if config.mode == "plan":
        plan = plan_project(
            project_dir, project_config, report["findings"], model=config.model,
        )
        if plan:
            print("\n--- IMPROVEMENT PLAN ---")
            print(json.dumps(plan, indent=2))

    elif config.mode == "refine":
        plan = plan_project(
            project_dir, project_config, report["findings"], model=config.model,
        )
        if not plan:
            log.warning("No plan generated for %s — skipping refine", name)
            return

        if not isinstance(plan, dict):
            log.error("Invalid plan for %s — skipping refine", name)
            return
        errors = plan_errors(plan, project_dir=project_dir, require_complete=True)
        if errors:
            log.error("Invalid plan for %s — skipping refine: %s", name, errors)
            return
        print(json.dumps(plan, indent=2))
        if not plan["improvements"]:
            log.info("No improvements proposed for %s — skipping refine", name)
            return
        if not sys.stdin.isatty():
            log.warning("Approval requires an interactive terminal — skipping refine for %s", name)
            return
        try:
            approval = input(f"Approve execution of this plan for {repo}? [y/N] ")
        except EOFError:
            approval = ""
        if approval.strip().lower() not in {"y", "yes"}:
            log.info("Plan not approved for %s — skipping refine", name)
            return

        log.info(
            "Executing %d improvements on %s...",
            len(plan.get("improvements", [])),
            name,
        )
        success = refine_project(
            project_dir,
            project_config,
            plan,
            repo,
            dry_run=config.dry_run,
            model=config.model,
        )
        if success:
            log.info("PR created for %s", name)
        else:
            log.info("No PR created for %s (no changes or dry run)", name)

    elif config.mode == "file-ideas":
        # The deterministic report above is printed for every project, so scores and
        # the Telegram summary still cover the whole fleet. Only the Foundry planning
        # below is gated, and only on a manifest sweep.
        if config.gate_on_activity:
            planning_due, reason = should_plan_repo(
                repo, project_dir, priority=config.priorities.get(repo)
            )
            if not planning_due:
                log.info("Skipping Foundry planning for %s — %s", name, reason)
                return
            log.info("Planning %s — %s", name, reason)

        plan = plan_project(
            project_dir, project_config, report["findings"], model=config.model,
        )
        if plan:
            filed_count = file_ideas_for_plan(repo, plan, dry_run=config.dry_run)
            log.info("Filed %d technical ideas for %s", filed_count, name)
        else:
            log.warning("No technical plan generated for %s", name)

        # Observe-first functional ideation (default off; workflow sets 'propose').
        fmode = _functional_mode()
        if fmode != "off" and project_config.stage in FUNCTIONAL_STAGES:
            log.info("Functional ideation (%s) for %s...", fmode, name)
            # In cards mode, feed past failures back to the generator: a 👎 in Telegram
            # reshapes the next proposals, and so does a build that was thrown away.
            avoid = (
                _format_avoid_context(
                    _recent_declined_reasons(repo), _abandoned_after_build(repo)
                )
                if fmode == "cards"
                else ""
            )
            fplan = plan_functional(
                project_dir, project_config, model=config.model, avoid_context=avoid
            )
            if fplan:
                print(json.dumps({"project": name, "repo": repo, "functional_plan": fplan}, indent=2))
                handle_functional_ideas(repo, fplan, mode=fmode, dry_run=config.dry_run)
            else:
                log.warning("No functional plan generated for %s", name)


if __name__ == "__main__":
    main()
