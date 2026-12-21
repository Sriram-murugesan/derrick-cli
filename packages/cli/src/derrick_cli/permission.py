"""Asking the user whether a tool may run."""

import difflib
import json
from pathlib import Path

from derrick_engine.contracts import (
    InvalidToolArgumentsError,
    Permission,
    PermissionDecision,
    ToolCall,
)
from derrick_engine.sandbox import Workspace, WorkspaceError, replace_text
from rich.panel import Panel
from rich.text import Text

from derrick_cli.input import choose
from derrick_cli.terminal import ORANGE, Terminal
from derrick_cli.text import clean

MAX_LINES = 30

_NAMES = {
    "list_files": "List",
    "find_files": "Find",
    "search_files": "Search",
    "read_file": "Read",
    "edit_file": "Edit",
    "write_file": "Write",
    "run_command": "Run",
    "git": "Git",
    "remember": "Remember",
    "inspect_repository": "Look at the project",
    "submit_plan": "Propose a plan",
}
_DECISIONS = {
    "y": PermissionDecision.ALLOW_ONCE,
    "a": PermissionDecision.ALLOW_FOR_SESSION,
    "n": PermissionDecision.DENY,
}

type Line = tuple[str, str]
"""Some text, and its style."""


async def ask_permission(
    terminal: Terminal,
    call: ToolCall,
    workspace: Path | None,
    permissions: frozenset[Permission] = frozenset(),
    *,
    in_plan: bool = False,
) -> PermissionDecision:
    """Show exactly what would happen, and ask.

    Anything cut short is said to be, so that nothing can hide at the end. `in_plan` is for a
    plan's step, which is undone from `derrick plans run`, not with chat's /undo.
    """
    title, lines = _describe(call, workspace)
    destructive = Permission.FILESYSTEM_DESTROY in permissions
    irreversible = Permission.FILESYSTEM_IRREVERSIBLE in permissions
    sensitive = Permission.FILESYSTEM_SENSITIVE in permissions
    again = "this exact command" if destructive else name_of(call.name)
    limit = MAX_LINES
    while True:
        show_lines(terminal, title, lines, limit)
        if sensitive:
            terminal.say(
                "This file may hold passwords or keys, which the model would see. Derrick asks "
                "every time.",
                "bold yellow",
            )
        if irreversible:
            terminal.say(
                "Derrick can't undo this. The project is too big to save a copy of first, or has "
                "a file that can't be copied.",
                "bold red",
            )
        elif destructive:
            # Shown for every command, as Derrick doesn't guess what one does. So it is quiet,
            # leaving the strong colours for the warnings above.
            undo = "Undoing the step in derrick plans run" if in_plan else "/undo"
            terminal.say(
                f"Commands can change or delete files. {undo} can put files back, but nothing "
                "else.",
                "dim",
            )
        options = [
            ("y", "Yes"),
            (
                "a",
                f"Yes, and don't ask about {again} again in this {'step' if in_plan else 'chat'}",
            ),
            ("n", "No"),
        ]
        if call.name == "remember" or irreversible or sensitive:
            del options[1]  # Derrick always asks
        if len(lines) > limit:
            options.append(("v", f"View all {len(lines)} lines first"))
        answer = await choose("Allow this?", options)
        if answer != "v":
            return _DECISIONS[answer]
        limit = len(lines)


def summarize(call: ToolCall) -> str:
    """One line about a call, such as Read(main.py)."""
    name = name_of(call.name)
    try:
        values = call.parse_arguments()
    except InvalidToolArgumentsError:
        return name
    keys = ("command", "pattern", "path", "action", "text")
    first = next((str(values[key]) for key in keys if values.get(key)), "")
    line = first.replace("\n", "↵ ")
    return f"{name}({line[:80]}{'…' if len(line) > 80 else ''})" if line else name


def name_of(tool: str) -> str:
    return _NAMES.get(tool, tool)


def show_lines(terminal: Terminal, title: str, lines: list[Line], limit: int) -> None:
    body = Text("\n").join(Text(clean(text), style) for text, style in lines[:limit])
    if len(lines) > limit:
        body.append(f"\n… {len(lines) - limit} more lines", "bold yellow")
    terminal.say()
    terminal.show(Panel(body, title=Text(clean(title)), title_align="left", border_style=ORANGE))


def _describe(call: ToolCall, workspace: Path | None) -> tuple[str, list[Line]]:
    try:
        values = call.parse_arguments()
    except InvalidToolArgumentsError:
        return call.name, _plain(call.arguments_json)
    match call.name, values:
        case "run_command", {"command": str(command), **rest} if not rest:
            return "Run this command", _plain(command)
        case "write_file", {"path": str(path), "content": str(content), **rest} if not rest:
            if (old := _read(workspace, path)) is not None:
                return f"Change {path}", _diff(old, content)
            return f"Write {path}", _plain(content)
        case "edit_file", {
            "path": str(path),
            "old_text": str(old),
            "new_text": str(new),
            **rest,
        } if rest.keys() <= {"replace_all"} and isinstance(rest.get("replace_all", False), bool):
            if (text := _read(workspace, path)) is not None:
                try:
                    changed = replace_text(text, old, new, everywhere=bool(rest.get("replace_all")))
                except WorkspaceError as exc:
                    return f"Change {path}", [(f"This won't work: {exc}", "yellow")]
                return f"Change {path}", _diff(text, changed)
        case "remember", {"text": str(text), **rest} if not rest:
            return "Remember this about the project, in every chat", _plain(text)
    # Text is shown as it is, not as JSON, because \n and \" are hard to read.
    fields = [
        f"{name}: {value if isinstance(value, str) else json.dumps(value)}"
        for name, value in values.items()
    ]
    return call.name, _plain("\n".join(fields))


def _plain(text: str) -> list[Line]:
    return [(line, "") for line in text.split("\n")]


def _read(workspace: Path | None, path: str) -> str | None:
    """A file as it is now, if it can be compared with."""
    if workspace is None:
        return None
    try:
        return Workspace(workspace).read(path, 1_000_000).decode()
    except (WorkspaceError, UnicodeDecodeError):
        return None


def _diff(old: str, new: str) -> list[Line]:
    styles = {"+": "green", "-": "red", "@": "cyan"}
    lines = list(difflib.unified_diff(old.split("\n"), new.split("\n"), lineterm="", n=3))[2:]
    return [(line, styles.get(line[:1], "dim")) for line in lines] or [("(no changes)", "dim")]
