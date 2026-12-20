"""Undoing Derrick's latest change to files."""

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from derrick_engine.host import Engine, UndoAction, UndoFile, UndoPlan, UndoResult

from derrick_cli.input import choose
from derrick_cli.permission import MAX_LINES, Line, name_of, show_lines
from derrick_cli.terminal import Terminal

_VERBS = {
    UndoAction.RESTORE: ("restore", ""),
    UndoAction.BRING_BACK: ("bring back", "green"),
    UndoAction.REMOVE: ("remove", "red"),
}


async def undo(engine: Engine, terminal: Terminal, workspace: Path, session_id: str) -> bool:
    """Show what would be undone, and do it if the user agrees.

    Returns whether any files changed. Raises `UndoError`.
    """
    plan = await engine.undo.preview(workspace)
    if plan is None:
        terminal.say(
            "There is nothing to undo. Derrick hasn't changed any files in this project, or they "
            "are already as they were.",
            "dim",
        )
        return False
    answer = await _ask(terminal, plan, session_id)
    if answer == "n":
        terminal.say("Nothing was changed.", "dim")
        return False
    if answer == "l":
        await engine.undo.leave(plan)
        terminal.say("Left as they are. The next /undo will be of something earlier.", "dim")
        return False
    terminal.start_activity("Undoing")
    try:
        result = await engine.undo.apply(plan, overwrite=answer == "o")
    finally:
        terminal.stop_activity()
    _report(terminal, result)
    return bool(result.done)


async def _ask(terminal: Terminal, plan: UndoPlan, session_id: str) -> str:
    where = "" if plan.session_id == session_id else ", in another chat"
    title = f"Undo this, from {_ago(plan.created_at)}{where}"
    lines = _describe(plan)
    limit = MAX_LINES
    while True:
        show_lines(terminal, title, lines, limit)
        if plan.interrupted:
            terminal.say(
                "Derrick was stopped before this finished, so it can't tell its own changes from "
                "yours. Undoing it would undo everything listed, whoever did it.",
                "bold yellow",
            )
        elif plan.conflicts:
            terminal.say(
                "Some of these have changed since Derrick changed them. Undoing those would lose "
                "the later changes, and they can't be got back.",
                "bold yellow",
            )
        options = _options(plan)
        if len(lines) > limit:
            options.append(("v", f"View all {len(lines)} lines first"))
        answer = await choose("Undo it?", options)
        if answer != "v":
            return answer
        limit = len(lines)


def _describe(plan: UndoPlan) -> list[Line]:
    subject = f"({one_line(plan.subject)})" if plan.subject else ""
    lines: list[Line] = [(f"{name_of(plan.tool)}{subject}", "bold"), ("", "")]
    lines += file_lines(plan.files, interrupted=plan.interrupted)
    return lines


def file_lines(files: Sequence[UndoFile], *, interrupted: bool = False) -> list[Line]:
    """What undoing would do to each file, marking those that changed since.

    If the whole operation was `interrupted`, the user is told so once instead.
    """
    lines: list[Line] = []
    for file in files:
        verb, style = _VERBS[file.action]
        line = f"{verb} {one_line(file.path)}"
        if file.interrupted and not interrupted:
            line, style = f"{line}  (changed by something interrupted)", "yellow"
        elif file.conflict and not interrupted:
            line, style = f"{line}  (changed since)", "yellow"
        lines.append((line, style))
    return lines


def _options(plan: UndoPlan) -> list[tuple[str, str]]:
    no = ("n", "No, do nothing")
    leave = ("l", "Leave these as they are for good, so I can undo something earlier")
    conflicts = len(plan.conflicts)
    if not conflicts:
        return [("y", "Yes"), no, leave]
    if conflicts == len(plan.files):
        return [("o", "Yes, and lose the later changes"), no, leave]
    return [
        ("y", "Only those that haven't changed since"),
        ("o", "All of them, and lose the later changes"),
        no,
        leave,
    ]


def _report(terminal: Terminal, result: UndoResult) -> None:
    if result.done:
        count = len(result.done)
        terminal.say(f"Undone: {count} {'file or folder' if count == 1 else 'files or folders'}.")
    else:
        terminal.say("Nothing was changed.", "yellow")
    for path, why in result.kept:
        terminal.say(f"Left alone: {one_line(path)} ({why})", "yellow", indent=2)
    for path, why in result.failed:
        terminal.say(f"Failed: {one_line(path)} ({why})", "red", indent=2)
    if result.failed:
        terminal.say("To try those again, use /undo again.", "yellow")


def one_line(text: str) -> str:
    # A line break in a name could otherwise look like another file.
    return text.replace("\n", "↵ ")


def _ago(time: datetime) -> str:
    minutes = int((datetime.now(UTC) - time).total_seconds() // 60)
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if (number := minutes // size) > 0:
            return f"{number} {unit}{'' if number == 1 else 's'} ago"
    return "just now"
