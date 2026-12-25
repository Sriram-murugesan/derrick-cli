"""What the runtime tells interfaces while a task runs."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, TypeAdapter

from derrick_engine.contracts._base import Contract, NonEmptyStr, new_id, utc_now
from derrick_engine.contracts.commands import PermissionDecision
from derrick_engine.contracts.execution import ExecutionResult
from derrick_engine.contracts.model import ProviderErrorKind, TokenUsage
from derrick_engine.contracts.tools import Permission, ToolCall


class FailureReason(StrEnum):
    ITERATION_LIMIT = "iteration_limit"
    TIMEOUT = "timeout"
    PROVIDER_ERROR = "provider_error"
    OUTPUT_LIMIT = "output_limit"
    """The model's answer was cut off because it was too long."""
    CONTENT_FILTER = "content_filter"
    INSTRUCTIONS = "instructions"
    """An instruction file could not be used."""
    SESSION = "session"
    """The conversation could not be loaded or saved."""
    INTERNAL_ERROR = "internal_error"


class _Event(Contract):
    schema_version: Literal[1] = 1
    id: NonEmptyStr = Field(default_factory=new_id)
    task_id: NonEmptyStr
    sequence: int = Field(ge=0)
    """Increases within a task. Order by this, not by timestamp.

    There are gaps where deltas were merged for a slow reader.
    """
    timestamp: AwareDatetime = Field(default_factory=utc_now)


class TaskStarted(_Event):
    type: Literal["task_started"] = "task_started"
    request_id: NonEmptyStr


class TextDelta(_Event):
    type: Literal["text_delta"] = "text_delta"
    text: str


class ModelCallCompleted(_Event):
    type: Literal["model_call_completed"] = "model_call_completed"
    iteration: int = Field(ge=1)
    usage: TokenUsage | None = None


class ModelCallFailed(_Event):
    """Any text since the last model call is incomplete, and should be discarded."""

    type: Literal["model_call_failed"] = "model_call_failed"
    iteration: int = Field(ge=1)
    message: NonEmptyStr
    """The provider's message, cleaned of secrets but otherwise untrusted."""
    will_retry: bool
    kind: ProviderErrorKind | None = None


class ModelCallWaiting(_Event):
    """A model call failed in a way worth trying again, and Derrick is waiting to."""

    type: Literal["model_call_waiting"] = "model_call_waiting"
    iteration: int = Field(ge=1)
    seconds: float = Field(ge=0)
    attempt: int = Field(ge=2)
    """The attempt about to be made."""
    max_attempts: int = Field(ge=2)
    reason: ProviderErrorKind


class ContextShortened(_Event):
    """The conversation got too long for the model, so it no longer sees all of it."""

    type: Literal["context_shortened"] = "context_shortened"


class ToolCallRequested(_Event):
    """The model asked for a tool. Nothing has been checked or run yet."""

    type: Literal["tool_call_requested"] = "tool_call_requested"
    call: ToolCall


class PermissionRequested(_Event):
    """The task is paused until a `ResolvePermission` command arrives."""

    type: Literal["permission_requested"] = "permission_requested"
    permission_request_id: NonEmptyStr
    call: ToolCall
    permissions: frozenset[Permission] = Field(min_length=1)


class PermissionResolved(_Event):
    type: Literal["permission_resolved"] = "permission_resolved"
    permission_request_id: NonEmptyStr
    decision: PermissionDecision


class ToolExecutionStarted(_Event):
    type: Literal["tool_execution_started"] = "tool_execution_started"
    call_id: NonEmptyStr


class ToolExecutionProgress(_Event):
    type: Literal["tool_execution_progress"] = "tool_execution_progress"
    call_id: NonEmptyStr
    output: str


class ToolExecutionFinished(_Event):
    """Sent once for every `ToolCallRequested`, even if the tool never started."""

    type: Literal["tool_execution_finished"] = "tool_execution_finished"
    result: ExecutionResult


class TaskCompleted(_Event):
    type: Literal["task_completed"] = "task_completed"
    text: str


class TaskFailed(_Event):
    type: Literal["task_failed"] = "task_failed"
    reason: FailureReason
    message: NonEmptyStr
    provider_error: ProviderErrorKind | None = None
    """For `PROVIDER_ERROR`, what kind, so an interface can say what to do about it."""


class TaskCancelled(_Event):
    type: Literal["task_cancelled"] = "task_cancelled"


type AgentEvent = Annotated[
    TaskStarted
    | TextDelta
    | ModelCallCompleted
    | ModelCallFailed
    | ModelCallWaiting
    | ContextShortened
    | ToolCallRequested
    | PermissionRequested
    | PermissionResolved
    | ToolExecutionStarted
    | ToolExecutionProgress
    | ToolExecutionFinished
    | TaskCompleted
    | TaskFailed
    | TaskCancelled,
    Field(discriminator="type"),
]

AGENT_EVENT_ADAPTER: TypeAdapter[AgentEvent] = TypeAdapter(AgentEvent)
"""Validates serialized events."""
