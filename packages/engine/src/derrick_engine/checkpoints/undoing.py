"""What undoing would do, and what it did.

These are here rather than with the undoing itself, so that carrying out plans can use them too.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from derrick_engine.checkpoints.records import Change, Checkpoint, CheckpointStatus
from derrick_engine.sandbox import Entry


class UndoError(Exception):
    """Nothing was undone. The message is safe to show."""


class UndoAction(StrEnum):
    RESTORE = "restore"
    """Put back what it was before."""
    BRING_BACK = "bring back"
    """Create it again."""
    REMOVE = "remove"


@dataclass(frozen=True)
class UndoFile:
    path: str
    action: UndoAction
    conflict: bool
    """It has changed since the operation, so undoing would lose that too."""
    change: Change
    now: Entry | None
    """What was there when the user was shown this."""
    interrupted: bool = False
    """An operation that changed it was interrupted, so it may hold changes by others."""


@dataclass(frozen=True)
class UndoPlan:
    """What undoing one operation would do, to show the user first."""

    checkpoint: Checkpoint
    files: tuple[UndoFile, ...]

    @property
    def tool(self) -> str:
        return self.checkpoint.tool

    @property
    def subject(self) -> str:
        """Such as the command that ran."""
        return self.checkpoint.subject

    @property
    def created_at(self) -> datetime:
        return self.checkpoint.created_at

    @property
    def session_id(self) -> str:
        return self.checkpoint.session_id

    @property
    def interrupted(self) -> bool:
        """It never finished, so changes by others can't be told apart from its own."""
        return self.checkpoint.status is CheckpointStatus.OPEN

    @property
    def conflicts(self) -> tuple[UndoFile, ...]:
        return tuple(file for file in self.files if file.conflict)


@dataclass(frozen=True)
class Combined:
    """Everything a series of operations did to one path, as one change."""

    path: str
    before: Entry | None
    """Before the first of them."""
    after: Entry | None
    """After the last of them, if known."""
    interrupted: bool
    """One of them was interrupted, so what it left isn't known to be its own."""
    gap: bool
    """Something else changed it between two of them."""
    sources: tuple[tuple[Checkpoint, Change], ...]
    """The operations, oldest first, and what each did to it."""


@dataclass(frozen=True)
class StepUndoPlan:
    """What undoing everything a plan's step changed would do, to show the user first.

    Each file goes back to how it was before the step's first operation on it, which is how any
    earlier step left it.
    """

    workspace: Path
    sessions: tuple[str, ...]
    """Of every attempt at the step, oldest first."""
    files: tuple[UndoFile, ...]
    combined: tuple[Combined, ...]
    """For each file, in the same order."""
    only: frozenset[str] | None = None
    """Just these paths, if not everything."""

    @property
    def conflicts(self) -> tuple[UndoFile, ...]:
        return tuple(file for file in self.files if file.conflict)

    @property
    def interrupted(self) -> tuple[UndoFile, ...]:
        return tuple(file for file in self.files if file.interrupted)

    def same_as(self, other: "StepUndoPlan") -> bool:
        """Whether two previews would undo the same things in the same way."""
        return (self.workspace, self.sessions, self.files, self.only) == (
            other.workspace,
            other.sessions,
            other.files,
            other.only,
        )


@dataclass
class UndoResult:
    done: list[str] = field(default_factory=list)
    kept: list[tuple[str, str]] = field(default_factory=list)
    """Paths left as they are, and why."""
    failed: list[tuple[str, str]] = field(default_factory=list)
    """Paths that couldn't be changed, and why. Undoing again tries them again."""
