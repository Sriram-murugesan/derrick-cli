"""Requests that interfaces send to the runtime.

Commands may come from a browser, so they are untrusted. They carry no task origin: the
host process knows which interface it serves and sets the origin itself. The host must
also check the requested workspace and limits against its own policy.
"""

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from derrick_engine.contracts._base import Contract, NonEmptyStr
from derrick_engine.contracts.model import ModelRef
from derrick_engine.contracts.project import StepScope
from derrick_engine.contracts.task import TaskLimits, TaskPurpose


class PermissionDecision(StrEnum):
    ALLOW_ONCE = "allow_once"
    ALLOW_FOR_SESSION = "allow_for_session"
    DENY = "deny"


class _Command(Contract):
    schema_version: Literal[1] = 1


class StartTask(_Command):
    type: Literal["start_task"] = "start_task"
    request_id: NonEmptyStr
    """Chosen by the client. `TaskStarted` repeats it, so the client can match them up."""
    session_id: NonEmptyStr
    prompt: NonEmptyStr
    model: ModelRef
    workspace: Path | None = None
    limits: TaskLimits = TaskLimits()
    purpose: TaskPurpose = TaskPurpose.CHAT
    step: StepScope | None = None
    """For an execute task: the step it carries out, which limits what it may change."""


class CancelTask(_Command):
    type: Literal["cancel_task"] = "cancel_task"
    task_id: NonEmptyStr


class ResolvePermission(_Command):
    type: Literal["resolve_permission"] = "resolve_permission"
    task_id: NonEmptyStr
    permission_request_id: NonEmptyStr
    decision: PermissionDecision


type AgentCommand = Annotated[
    StartTask | CancelTask | ResolvePermission, Field(discriminator="type")
]

AGENT_COMMAND_ADAPTER: TypeAdapter[AgentCommand] = TypeAdapter(AgentCommand)
"""Validates commands arriving from a client."""
