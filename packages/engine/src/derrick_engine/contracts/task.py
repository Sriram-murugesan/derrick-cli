"""Agent tasks and their lifecycle."""

from enum import StrEnum
from pathlib import Path
from typing import Self

from pydantic import AwareDatetime, Field, field_validator, model_validator

from derrick_engine.contracts._base import Contract, NonEmptyStr, new_id, utc_now
from derrick_engine.contracts.model import ModelRef
from derrick_engine.contracts.project import StepScope


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_FOR_PERMISSION = "waiting_for_permission"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return not _TRANSITIONS[self]


_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset({TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.WAITING_FOR_PERMISSION,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.WAITING_FOR_PERMISSION: frozenset(
        {TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.CANCELLED}
    ),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


class InvalidTaskTransitionError(ValueError):
    """A task was moved to a status it cannot reach from its current one."""


class TaskOrigin(StrEnum):
    """The interface a task came from. Decides which tools it may use."""

    CLI = "cli"
    BROWSER = "browser"


class TaskPurpose(StrEnum):
    """What a task is for. Decides, with its origin, which tools it may use."""

    CHAT = "chat"
    """Help with the project, using any tool the user allows."""
    PLAN = "plan"
    """Propose a plan. Can only look at the project, never change it or run commands."""
    EXECUTE = "execute"
    """Carry out one step of an approved plan. Can change only the files the step names, and
    every change still needs permission as usual."""


class TaskLimits(Contract):
    max_iterations: int = Field(default=50, ge=1, le=1000)
    """Model calls allowed before the task fails."""
    timeout_seconds: float | None = Field(default=None, gt=0)


class AgentTask(Contract):
    id: NonEmptyStr = Field(default_factory=new_id)
    session_id: NonEmptyStr
    prompt: NonEmptyStr
    model: ModelRef
    origin: TaskOrigin
    """Set by the host process. Never taken from a client message."""
    purpose: TaskPurpose = TaskPurpose.CHAT
    step: StepScope | None = None
    """The step an execute task carries out. Only execute tasks have one, and they must."""
    workspace: Path | None = None
    """The directory file tools are confined to. None means no file access."""
    limits: TaskLimits = TaskLimits()
    status: TaskStatus = TaskStatus.PENDING
    created_at: AwareDatetime = Field(default_factory=utc_now)

    @field_validator("workspace")
    @classmethod
    def _workspace_is_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("workspace must be an absolute path")
        return value

    @model_validator(mode="after")
    def _step_only_for_execution(self) -> Self:
        if (self.step is not None) != (self.purpose is TaskPurpose.EXECUTE):
            raise ValueError("an execute task needs a step, and only an execute task may have one")
        return self

    def with_status(self, status: TaskStatus) -> Self:
        """Return a copy in the new status, or raise `InvalidTaskTransitionError`."""
        if status not in _TRANSITIONS[self.status]:
            raise InvalidTaskTransitionError(f"cannot go from {self.status} to {status}")
        return self.model_copy(update={"status": status})
