"""Works out how risky each step of a plan is, by fixed rules.

Risk is only advice for the user reading the plan. It allows and refuses nothing: every change still
needs permission when it is made.
"""

import re
from pathlib import PurePosixPath

from derrick_engine.contracts import (
    FileChange,
    PlanStepDraft,
    RepositoryFacts,
    RiskLevel,
    StepRisk,
)
from derrick_engine.sandbox import is_secret_path, is_sensitive_path

# More files than this in one step is hard to review.
MANY_FILES = 10

# Changing these changes what is installed, built, deployed or run, or the data's shape.
_BUILD_FILE = re.compile(
    r"pyproject\.toml|setup\.(py|cfg)|requirements[\w.-]*\.(txt|in)|constraints[\w.-]*\.txt"
    r"|pipfile(\.lock)?|poetry\.lock|uv\.lock|package(-lock)?\.json|yarn\.lock|pnpm-lock\.yaml"
    r"|go\.(mod|sum)|cargo\.(toml|lock)|gemfile(\.lock)?|pom\.xml|build\.gradle(\.kts)?"
    r"|makefile|dockerfile([\w.-]*)?|[\w.-]*\.dockerfile|docker-compose[\w.-]*\.ya?ml"
    r"|compose\.ya?ml|\.gitlab-ci\.yml|jenkinsfile|[\w.-]*\.tf|\.pre-commit-config\.yaml",
    re.IGNORECASE,
)
_BUILD_DIRECTORY = re.compile(r"\.github|\.circleci|migrations|alembic|terraform", re.IGNORECASE)
_TEST_DIRECTORY = re.compile(r"tests?|__tests__|specs?", re.IGNORECASE)
_TEST_FILE = re.compile(
    r"test_[\w.-]+\.py|[\w.-]+_test\.(py|go)|[\w.-]+\.(test|spec)\.\w+|conftest\.py",
    re.IGNORECASE,
)
_DOCUMENT = re.compile(r"[\w.-]+\.(md|rst|adoc|txt)|license|changelog|authors", re.IGNORECASE)


def assess(step: PlanStepDraft, facts: RepositoryFacts) -> StepRisk:
    """How risky a step is: the highest of the model's estimate and what the rules find."""
    found: list[tuple[RiskLevel, str]] = []
    paths = [impact.path for impact in step.files]
    dirty = facts.git.dirty if facts.git else frozenset()

    if any(impact.change is FileChange.DELETE for impact in step.files):
        found.append((RiskLevel.HIGH, "deletes files"))
    if any(is_secret_path(PurePosixPath(path)) for path in paths):
        found.append((RiskLevel.HIGH, "touches a file with secrets, which Derrick can't change"))
    elif any(is_sensitive_path(path) for path in paths):
        found.append((RiskLevel.HIGH, "touches a file that may hold secrets"))
    if any(_is_build_file(path) for path in paths):
        found.append((RiskLevel.HIGH, "changes what is installed, built, deployed or migrated"))
    if uncommitted := sorted(path for path in paths if path in dirty):
        found.append((RiskLevel.HIGH, f"changes files you haven't committed: {_few(uncommitted)}"))
    if len(paths) > MANY_FILES:
        found.append((RiskLevel.HIGH, f"changes {len(paths)} files"))
    if any(
        impact.change is FileChange.MODIFY and not _is_test_or_document(impact.path)
        for impact in step.files
    ):
        found.append((RiskLevel.MEDIUM, "changes existing code"))

    computed = RiskLevel.highest(*(level for level, _ in found))
    level = RiskLevel.highest(computed, step.risk)
    reasons = [reason for _, reason in found]
    if step.risk.rank > computed.rank or not reasons:
        reasons.append(f"estimated {step.risk}: {step.risk_reason}")
    return StepRisk(step=step.id, level=level, reasons=tuple(reasons))


def _is_build_file(path: str) -> bool:
    *directories, name = path.split("/")
    return _BUILD_FILE.fullmatch(name) is not None or any(
        _BUILD_DIRECTORY.fullmatch(directory) for directory in directories
    )


def _is_test_or_document(path: str) -> bool:
    *directories, name = path.split("/")
    if _TEST_FILE.fullmatch(name) or any(_TEST_DIRECTORY.fullmatch(d) for d in directories):
        return True
    return _DOCUMENT.fullmatch(name) is not None or (bool(directories) and directories[0] == "docs")


def _few(paths: list[str]) -> str:
    shown = ", ".join(paths[:3])
    return shown if len(paths) <= 3 else f"{shown} and {len(paths) - 3} more"
