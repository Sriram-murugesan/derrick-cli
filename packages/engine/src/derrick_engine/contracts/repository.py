"""What Derrick learns about a project by looking at it, without changing or running anything.

`derrick_engine.repository` gathers a `RepositoryProfile`. Its `facts` are what a plan is checked
against. Everything else describes the project for the model, and comes from the project's own
files, so is data, never instructions.
"""

from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Any, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from derrick_engine.contracts._base import Contract, NonEmptyStr


def _check_relative_path(path: str) -> str:
    """A path inside the project, written with "/". It need not exist."""
    if not path or len(path) > 500 or "\\" in path or "\0" in path:
        raise ValueError("must be a path inside the project, written with /")
    if any(ord(character) < 32 for character in path):
        raise ValueError("must not contain control characters")
    parts = PurePosixPath(path).parts
    if path.startswith("/") or not parts:
        raise ValueError("must be relative to the project")
    if any(part in (".", "..") for part in path.split("/")) or path.endswith("/"):
        raise ValueError("must name a file, without . or ..")
    if parts[0].casefold() == ".git":
        raise ValueError("must not be inside .git")
    return path


RelativePath = Annotated[str, AfterValidator(_check_relative_path)]


class GitState(StrEnum):
    REPOSITORY = "repository"
    NOT_A_REPOSITORY = "not_a_repository"
    UNAVAILABLE = "unavailable"
    """There may be a repository, but Git couldn't be used safely: there is no sandbox, the
    repository is in a folder above the project, or Git failed."""


class GitBaseline(Contract):
    """The repository's state when it was looked at."""

    head: str | None = None
    """None before the first commit."""
    branch: str | None = None
    """None if HEAD is detached."""
    dirty: frozenset[RelativePath] = frozenset()
    """Files with changes the user hasn't committed."""


class RepositoryFacts(Contract):
    """What a plan is checked against."""

    files: frozenset[RelativePath]
    complete: bool
    """False if looking stopped early, so a file missing from `files` may still exist."""
    git: GitBaseline | None
    """Only for a repository Git could read. Otherwise changes can't be compared with a commit."""
    git_state: GitState = GitState.NOT_A_REPOSITORY
    """If not given, follows from `git`."""
    git_problem: str | None = None
    """Why Git couldn't be used, if there may be a repository but it couldn't. Safe to show."""

    @model_validator(mode="before")
    @classmethod
    def _default_state(cls, data: Any) -> Any:
        if isinstance(data, dict) and "git_state" not in data:
            has_git = data.get("git") is not None
            state = GitState.REPOSITORY if has_git else GitState.NOT_A_REPOSITORY
            return {**data, "git_state": state}
        return data

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.git is not None) != (self.git_state is GitState.REPOSITORY):
            raise ValueError("git is given exactly when git_state is repository")
        return self


Discovered = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class Finding(Contract):
    """Something learned from one of the project's files."""

    value: Discovered
    """From the project, so not trusted: control codes are shown and secrets removed."""
    source: RelativePath


class LanguageCount(Contract):
    name: NonEmptyStr
    files: int = Field(ge=1)


class RepositoryProfile(Contract):
    """A bounded description of a project. Nothing in it was run, and no secret file was read."""

    facts: RepositoryFacts
    languages: tuple[LanguageCount, ...] = ()
    """Most files first."""
    manifests: tuple[RelativePath, ...] = ()
    """Files that say how the project is built, installed or deployed."""
    frameworks: tuple[Finding, ...] = ()
    entry_points: tuple[Finding, ...] = ()
    test_directories: tuple[RelativePath, ...] = ()
    test_files: int = Field(default=0, ge=0)
    test_commands: tuple[Finding, ...] = ()
    """How the project seems to run its tests. Never run by looking: only suggestions."""
    submodules: tuple[RelativePath, ...] = ()
    sensitive: frozenset[RelativePath] = frozenset()
    """Files that may hold secrets. Never read."""
    skipped: int = Field(default=0, ge=0)
    """Files whose names can't be used in a plan, such as ones with control characters."""
    warnings: tuple[str, ...] = ()

    @property
    def git_state(self) -> GitState:
        return self.facts.git_state
