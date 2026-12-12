"""Configuration and project.yaml parsing."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

DEFAULT_FOUNDRY_DEPLOYMENT = "gpt-6-luna"
# gpt-4o-mini and gpt-4.1 retire 2027-04-14 and are deliberately absent. The
# prepared gpt-6-sol deep path stays blocked until it is separately verified.
SUPPORTED_FOUNDRY_DEPLOYMENTS = frozenset({"gpt-6-luna"})


def require_foundry_deployment(deployment: str) -> str:
    """Reject any deployment outside the supported, non-retiring set."""
    if deployment not in SUPPORTED_FOUNDRY_DEPLOYMENTS:
        raise ValueError(
            "Unsupported Foundry deployment; only gpt-6-luna is enabled "
            "(the prepared gpt-6-sol deep path is not)."
        )
    return deployment


# The fields that say what a project is. from_yaml fills them in when a card leaves them
# out, so a sparse card still loads; validate() reports them so planning does not run on
# those defaults. Each value completes "add ..." in the repair message.
REQUIRED_CARD_FIELDS: dict[str, str] = {
    "name": "the project's name",
    "purpose": "a one-line description of what the project does",
    "users": "who the project is for",
    "stage": "where the project is, e.g. idea, mvp or active",
}


@dataclass(frozen=True)
class CardProblem:
    """A required project.yaml field that needs repair, with a field-specific message."""

    key: str
    message: str


@dataclass
class ProjectConfig:
    """Parsed project.yaml — the machine-readable project card."""

    name: str
    purpose: str
    users: str
    stage: str  # idea | research | mvp | active | complete | archived
    goals: list[str] = field(default_factory=list)
    similar: list[str] = field(default_factory=list)
    quality: list[str] = field(default_factory=list)
    # Required keys absent from the card, which from_yaml filled with defaults.
    defaulted: frozenset[str] = field(default=frozenset(), compare=False, repr=False)

    @classmethod
    def from_yaml(cls, path: Path) -> "ProjectConfig":
        """Load a project.yaml file."""
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not isinstance(data, Mapping):
            raise ValueError(  # noqa: TRY004 — invalid file content, not a caller's argument type
                f"{path}: expected a mapping root, got {type(data).__name__}"
            )

        return cls(
            name=data.get("name", path.parent.name),
            purpose=data.get("purpose", ""),
            users=data.get("users", ""),
            stage=data.get("stage", "active"),
            goals=cls._str_list(data.get("goals"), path, "goals"),
            similar=cls._str_list(data.get("similar"), path, "similar"),
            quality=cls._str_list(data.get("quality"), path, "quality"),
            defaulted=frozenset(key for key in REQUIRED_CARD_FIELDS if key not in data),
        )

    def validate(self) -> list[CardProblem]:
        """Return a problem for each required identity field the card lacks.

        The lists (goals, similar, quality) stay optional: an empty one narrows the plan,
        whereas a missing purpose or audience leaves the planner guessing what the
        project is. An empty result means the card is complete enough to plan on.
        """
        problems = []
        for key, hint in REQUIRED_CARD_FIELDS.items():
            value = getattr(self, key)
            if key in self.defaulted:
                problems.append(CardProblem(key, f"'{key}' is missing — add {hint}"))
            elif value is None or (isinstance(value, str) and not value.strip()):
                problems.append(CardProblem(key, f"'{key}' is empty — add {hint}"))
            elif not isinstance(value, str):
                problems.append(CardProblem(
                    key,
                    f"'{key}' should be text, not a {type(value).__name__} — give {hint}",
                ))
        return problems

    @staticmethod
    def _str_list(value: object, path: Path, key: str) -> list[str]:
        """Coerce a project.yaml list field to plain strings.

        These cards are hand-written, so a mistyped entry is a matter of time: a stray
        `- i18n: false` parses as a dict, and joining that raised a TypeError that killed
        the whole run mid-way through the projects. One malformed card should cost that
        card its detail, not the remaining projects, so anything unexpected is stringified
        and flagged rather than raised.
        """
        if value is None:
            return []
        if not isinstance(value, list):
            log.warning("%s: '%s' should be a list, got %s — ignoring", path, key, type(value).__name__)
            return []
        out = []
        for item in value:
            if isinstance(item, str):
                out.append(item)
            else:
                log.warning("%s: '%s' entry %r is not a string — coercing", path, key, item)
                out.append(str(item))
        return out

    def to_context(self) -> str:
        """Format as a context string for the LLM."""
        lines = [
            f"# {self.name}",
            f"Purpose: {self.purpose}",
            f"Users: {self.users}",
            f"Stage: {self.stage}",
        ]
        if self.goals:
            lines.append("Goals:")
            for g in self.goals:
                lines.append(f"  - {g}")
        if self.similar:
            lines.append(f"Similar products: {', '.join(self.similar)}")
        if self.quality:
            lines.append(f"Quality traits: {', '.join(self.quality)}")
        return "\n".join(lines)


@dataclass
class AutoRefineConfig:
    """Top-level configuration for an autoRefine run."""

    repos: list[str]  # e.g., ["samoletovs/golazo", "samoletovs/era"]
    mode: str = "evaluate"  # evaluate | plan | refine
    # Default model: cheap Foundry tier for daily scans of 11 repos.
    # Override via CLI --model or FOUNDRY_DEFAULT_DEPLOYMENT env var.
    # See AGENTS.md "Model strategy" for the tiered plan.
    model: str = DEFAULT_FOUNDRY_DEPLOYMENT
    dry_run: bool = False
    workdir: Path = field(default_factory=lambda: Path("/tmp/autorefine"))
    # True only for a manifest-driven sweep of every project. Such a sweep re-plans
    # projects that have not changed since the last one, which is the bulk of the
    # Foundry bill; see should_plan_repo in main.py. An explicit --repo is a human
    # asking for this project now, so it is never gated.
    gate_on_activity: bool = False
    # {repo_slug: "top"|"normal"|"low"} from the workspace manifest. Scales the
    # rotation floor in should_plan_repo, so flagship projects come round sooner
    # than experiments nobody has touched since spring. Empty means everything is
    # treated as `normal` — a missing manifest must never silently demote a project.
    priorities: dict[str, str] = field(default_factory=dict)
