"""Tool definitions, and the calls models make to them."""

import json
import math
from enum import StrEnum
from typing import Annotated, NoReturn, Self

from pydantic import Field, StringConstraints, TypeAdapter, ValidationError, model_validator

from derrick_engine.contracts._base import Contract, JsonObject, NonEmptyStr

# The character set and length that OpenAI-compatible APIs accept for function names.
ToolName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class Permission(StrEnum):
    """A capability a tool needs. The permission policy decides whether to grant it."""

    FILESYSTEM_READ = "filesystem.read"
    FILESYSTEM_WRITE = "filesystem.write"
    FILESYSTEM_DESTROY = "filesystem.destroy"
    """Change or delete any file in the workspace, without saying which."""
    FILESYSTEM_SENSITIVE = "filesystem.sensitive"
    """Read files whose names suggest they hold secrets, such as prod.yaml, or anything in .git.
    Added to a call, not stated by a tool."""
    FILESYSTEM_IRREVERSIBLE = "filesystem.irreversible"
    """Change files in a way that Derrick can't undo. Added to a call, not stated by a tool."""
    PROCESS_EXECUTE = "process.execute"
    NETWORK_ACCESS = "network.access"
    BROWSER_READ = "browser.read"
    BROWSER_INTERACT = "browser.interact"
    MEMORY_WRITE = "memory.write"
    PLAN_PROPOSE = "plan.propose"
    """Save a proposed plan as a draft. Changes nothing in the project, and allows nothing."""
    PLAN_REPORT = "plan.report"
    """Say how carrying out a step went. Changes nothing: the user decides whether it is done."""
    PLAN_OUT_OF_SCOPE = "plan.out_of_scope"
    """Change a file the step being carried out doesn't name. Always refused."""


class ToolDefinition(Contract):
    """What a tool does, what it accepts, and what it needs permission for."""

    name: ToolName
    description: NonEmptyStr
    input_schema: JsonObject
    """JSON Schema for the arguments. Must describe an object."""
    permissions: frozenset[Permission]
    """Required even when empty, so that needing no permissions is a deliberate statement."""
    timeout_seconds: float = Field(default=30.0, gt=0, le=3600)

    @model_validator(mode="after")
    def _schema_describes_object(self) -> Self:
        if self.input_schema.get("type") != "object":
            raise ValueError('input_schema must have "type": "object"')
        return self


class InvalidToolArgumentsError(ValueError):
    """A model produced tool arguments that are not a JSON object."""


class ToolCall(Contract):
    """A model's request to run a tool. Everything in it is untrusted.

    Arguments stay as the raw string because models emit malformed JSON. Keeping it lets
    the runtime show the model its mistake instead of failing the whole response.
    """

    id: NonEmptyStr
    name: str
    """Not a `ToolName`: a model may invent a name, which must be reportable."""
    arguments_json: str

    def parse_arguments(self) -> JsonObject:
        """Decode the arguments. They must still be checked against the tool's schema."""
        try:
            value = json.loads(
                self.arguments_json, parse_constant=_reject_constant, parse_float=_finite_float
            )
            return _JSON_OBJECT.validate_python(value)
        except (ValidationError, ValueError, RecursionError) as exc:
            raise InvalidToolArgumentsError(
                f"arguments for tool {self.name!r} are not a valid JSON object"
            ) from exc


_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # e.g. 1e999
        raise ValueError(f"{text} is out of range")
    return value
