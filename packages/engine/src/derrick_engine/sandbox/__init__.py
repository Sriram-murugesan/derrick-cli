"""Keeps tools inside the user's workspace."""

from derrick_engine.sandbox.edits import replace_text
from derrick_engine.sandbox.errors import WorkspaceError
from derrick_engine.sandbox.git import GIT_COMMAND
from derrick_engine.sandbox.programs import PROJECT_ENVIRONMENT, project_environment
from derrick_engine.sandbox.sandbox import CommandResult, Sandbox, find_hidden
from derrick_engine.sandbox.scan import Identity
from derrick_engine.sandbox.secrets import (
    REMOVED,
    SECRET_PATTERNS,
    is_secret_path,
    is_sensitive_path,
    remember_secrets,
    remove_secrets,
)
from derrick_engine.sandbox.tree import Entry, Read, Tree
from derrick_engine.sandbox.workspace import UNINTERESTING, Workspace

__all__ = [
    "GIT_COMMAND",
    "PROJECT_ENVIRONMENT",
    "REMOVED",
    "SECRET_PATTERNS",
    "UNINTERESTING",
    "CommandResult",
    "Entry",
    "Identity",
    "Read",
    "Sandbox",
    "Tree",
    "Workspace",
    "WorkspaceError",
    "find_hidden",
    "is_secret_path",
    "is_sensitive_path",
    "project_environment",
    "remember_secrets",
    "remove_secrets",
    "replace_text",
]
