"""Doing one task, without a conversation."""

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from derrick_engine.contracts import (
    AgentEvent,
    ContextShortened,
    ExecutionStatus,
    ModelCallFailed,
    ModelCallWaiting,
    ModelRef,
    Permission,
    PermissionDecision,
    PermissionRequested,
    ResolvePermission,
    StartTask,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    ToolCallRequested,
    ToolExecutionFinished,
    new_id,
)
from derrick_engine.host import Engine, UndoError

from derrick_cli.auth import with_hint
from derrick_cli.permission import summarize
from derrick_cli.terminal import Terminal
from derrick_cli.text import trying_again, waiting, warn_if_secret


@dataclass
class Outcome:
    answer: str | None
    """None if the task failed."""
    refused: int = 0
    """How many of the model's actions weren't allowed. If any, the task may not be done."""


async def run_task(
    engine: Engine,
    terminal: Terminal,
    *,
    prompt: str,
    model: ModelRef,
    workspace: Path | None,
    allowed: Collection[str],
) -> Outcome:
    """Do the task. Progress goes to the terminal.

    Nobody is there to ask, so only tools in `allowed` may do what needs permission, and only
    if it can be undone.
    """
    warn_if_secret(terminal, prompt)
    session_id = new_id()
    outcome = Outcome(None)
    await _follow(engine, terminal, prompt, model, workspace, allowed, session_id, outcome)
    if workspace is not None:
        await _report_changes(engine, terminal, workspace, session_id)
    return outcome


async def _report_changes(
    engine: Engine, terminal: Terminal, workspace: Path, session_id: str
) -> None:
    """Say how to undo, since a model can be misled into changing what it shouldn't."""
    try:
        plan = await engine.undo.preview(workspace)
    except UndoError:
        return
    if plan is not None and plan.session_id == session_id:
        terminal.say("Derrick changed files. To put them back: derrick, then /undo", "dim")


async def _follow(
    engine: Engine,
    terminal: Terminal,
    prompt: str,
    model: ModelRef,
    workspace: Path | None,
    allowed: Collection[str],
    session_id: str,
    outcome: Outcome,
) -> None:
    with engine.runtime.subscribe() as events:
        engine.runtime.send(
            StartTask(
                request_id=new_id(),
                session_id=session_id,
                prompt=prompt,
                model=model,
                workspace=workspace,
            )
        )
        async for event in events:
            match event:
                case PermissionRequested():
                    decision = PermissionDecision.DENY
                    if event.call.name not in allowed:
                        terminal.say(f"To let it do this: --allow {event.call.name}", "yellow")
                    elif Permission.FILESYSTEM_IRREVERSIBLE in event.permissions:
                        terminal.say("Derrick couldn't undo this, so won't do it.", "yellow")
                    elif Permission.FILESYSTEM_SENSITIVE in event.permissions:
                        terminal.say("That file may hold secrets, so needs a chat.", "yellow")
                    else:
                        decision = PermissionDecision.ALLOW_ONCE
                    engine.runtime.send(
                        ResolvePermission(
                            task_id=event.task_id,
                            permission_request_id=event.permission_request_id,
                            decision=decision,
                        )
                    )
                case ToolExecutionFinished() if event.result.status is ExecutionStatus.DENIED:
                    outcome.refused += 1  # asked about above, or denied by the config
                    _report(event, terminal)
                case TaskCompleted():
                    outcome.answer = event.text
                    return
                case TaskFailed():
                    terminal.error(with_hint(event.message, event.provider_error))
                    return
                case TaskCancelled():
                    return
                case _:
                    _report(event, terminal)


def _report(event: AgentEvent, terminal: Terminal) -> None:
    match event:
        case ToolCallRequested():
            terminal.say(f"● {summarize(event.call)}")
        case ToolExecutionFinished() if event.result.error:
            terminal.say(event.result.error, "yellow", indent=2)
        case ModelCallFailed() if event.will_retry:
            terminal.say(trying_again(event), "yellow")
        case ModelCallWaiting():
            terminal.say(waiting(event), "yellow")
        case ContextShortened():
            terminal.say("The task is getting long, so Derrick summarized the start.", "dim")
        case _:
            pass
