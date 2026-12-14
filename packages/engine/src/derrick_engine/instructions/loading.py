"""Builds the system message from instruction files.

This is the only module that may create a `SystemMessage`. Only text the user trusts can
go in: Derrick's own instructions, the user's, and those of a workspace the user has
approved. Earlier ones take priority.
"""

from collections.abc import Callable, Sequence
from importlib.resources import files
from pathlib import Path

from derrick_engine.config import config_dir
from derrick_engine.contracts import SystemMessage, TaskPurpose

USER_FILE = "instructions.md"
WORKSPACE_FILE = "DERRICK.md"
MAX_BYTES = 64 * 1024


class InstructionError(Exception):
    """An instruction file exists but cannot be used."""


_FOR_PURPOSE = {TaskPurpose.PLAN: "planning.md", TaskPurpose.EXECUTE: "executing.md"}


def load_system_message(
    workspace: Path | None = None,
    *,
    is_approved: Callable[[str], bool] = lambda text: False,
    user_directory: Path | None = None,
    memories: Sequence[str] = (),
    purpose: TaskPurpose = TaskPurpose.CHAT,
) -> SystemMessage:
    """Combine all the instructions that apply.

    A workspace's are left out unless `is_approved` accepts the text, because they will be
    obeyed. `user_directory` defaults to the config directory. `memories` must be things
    the user wrote or approved. Plan and execute tasks also get Derrick's instructions for them,
    which come before the user's, so take priority.
    """
    sections = [files(__package__).joinpath("core.md").read_text(encoding="utf-8")]
    if extra := _FOR_PURPOSE.get(purpose):
        sections.append(files(__package__).joinpath(extra).read_text(encoding="utf-8"))
    if text := _read(user_directory or config_dir(), USER_FILE):
        sections.append(f"# The user's instructions\n\n{text}")
    if memories:
        facts = "\n".join(f"- {memory}" for memory in memories)
        sections.append(f"# What the user asked you to remember\n\n{facts}")
    if workspace is not None:
        try:
            text = read_workspace_instructions(workspace)
        except InstructionError:
            text = ""  # it can't have been approved
        if text and is_approved(text):
            sections.append(f"# This workspace's instructions\n\n{text}")
    return SystemMessage(content="\n\n".join(section.strip() for section in sections))


def load_summary_instructions() -> SystemMessage:
    """How to summarize a conversation."""
    text = files(__package__).joinpath("summary.md").read_text(encoding="utf-8")
    return SystemMessage(content=text.strip())


def read_workspace_instructions(workspace: Path) -> str:
    """Read a workspace's instructions, to ask the user about. Empty if there are none."""
    return _read(workspace, WORKSPACE_FILE)


def _read(directory: Path, name: str) -> str:
    """Read an instruction file, or return nothing if there isn't one."""
    path = directory / name
    try:
        if not path.is_file():
            return ""
        # Otherwise a repository could have Derrick send any of the user's files to a model.
        if not path.resolve().is_relative_to(directory.resolve()):
            raise InstructionError(f"{path} links to a file outside its directory")
        with path.open("rb") as file:
            data = file.read(MAX_BYTES + 1)
    except OSError as exc:
        raise InstructionError(f"cannot read {path}: {type(exc).__name__}") from None
    if len(data) > MAX_BYTES:
        raise InstructionError(f"{path} is larger than {MAX_BYTES // 1024} KB")
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise InstructionError(f"{path} is not UTF-8 text") from None
