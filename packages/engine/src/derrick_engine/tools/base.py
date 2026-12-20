"""The interface that every tool implements."""

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from derrick_engine.contracts import AgentTask, Permission, ToolDefinition
from derrick_engine.sandbox import Workspace

_CHANGES_FILES = frozenset(
    {
        Permission.FILESYSTEM_WRITE,
        Permission.FILESYSTEM_DESTROY,
        Permission.PROCESS_EXECUTE,
    }
)


class ToolError(Exception):
    """A tool could not do what was asked. The message is shown to the model."""


@dataclass(frozen=True)
class ToolOutput:
    text: str
    truncated: bool = False
    error: str | None = None
    """Set if the tool failed but has output worth showing. Otherwise raise `ToolError`."""


@dataclass(frozen=True)
class ToolContext:
    workspace: Workspace | None
    report_progress: Callable[[str], None]
    task: AgentTask | None = None
    """The task the call is for. Only to describe it: permission was already decided."""

    def require_workspace(self) -> Workspace:
        if self.workspace is None:
            raise ToolError("this task has no workspace")
        return self.workspace


class Arguments(BaseModel):
    """Base for a tool's arguments, which become its input schema."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Tool[A: Arguments](ABC):
    """Something a model can do.

    Only `derrick_engine.execution` may call `run`, because it checks permission first.
    """

    name: ClassVar[str]
    description: ClassVar[str]
    permissions: ClassVar[frozenset[Permission]]
    timeout_seconds: ClassVar[float] = 30
    arguments_type: type[A]

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema=self.arguments_type.model_json_schema(),
            permissions=self.permissions,
            timeout_seconds=self.timeout_seconds,
        )

    def paths_changed(self, arguments: A) -> Sequence[str] | None:
        """The files a call would change, or None if it could change anything.

        They are saved first, so that the user can undo it.
        """
        return None if self.permissions & _CHANGES_FILES else ()

    def paths_read(self, arguments: A) -> Sequence[str]:
        """The files whose contents a call would show the model, if it says which."""
        return ()

    def subject(self, arguments: A) -> str:
        """What a call is about, to remind the user what they are undoing."""
        return ", ".join(self.paths_changed(arguments) or ())

    @abstractmethod
    async def run(self, arguments: A, context: ToolContext) -> ToolOutput:
        """Do it. On cancellation, stop everything that was started."""
