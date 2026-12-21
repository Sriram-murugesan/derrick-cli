"""Asking for a plan, without a conversation.

A planning task can only look at the project and propose a plan: the engine refuses anything
else, whatever is answered here. The plan shown afterwards is the one Derrick checked and kept,
not what the model says about it.
"""

from pathlib import Path

from derrick_engine.contracts import (
    ModelCallFailed,
    ModelCallWaiting,
    ModelRef,
    Permission,
    PermissionDecision,
    PermissionRequested,
    Plan,
    ResolvePermission,
    StartTask,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskPurpose,
    TaskStarted,
    ToolCallRequested,
    ToolExecutionFinished,
    new_id,
)
from derrick_engine.host import Engine

from derrick_cli.auth import with_hint
from derrick_cli.permission import ask_permission, summarize
from derrick_cli.terminal import Terminal
from derrick_cli.text import trying_again, waiting, warn_if_secret


async def make_plan(
    engine: Engine,
    terminal: Terminal,
    *,
    goal: str,
    model: ModelRef,
    workspace: Path,
    session_id: str | None = None,
) -> Plan | None:
    """Run a planning task, returning the plan it saved, if it saved one.

    `session_id` continues an earlier planning conversation, so that its new plan replaces the
    draft from that conversation. Progress goes to the terminal.
    """
    warn_if_secret(terminal, goal)
    request_id = new_id()
    task_id: str | None = None
    with engine.runtime.subscribe() as events:
        engine.runtime.send(
            StartTask(
                request_id=request_id,
                session_id=session_id or new_id(),
                prompt=goal,
                model=model,
                workspace=workspace,
                purpose=TaskPurpose.PLAN,
            )
        )
        async for event in events:
            if isinstance(event, TaskStarted) and event.request_id == request_id:
                task_id = event.task_id
            if task_id is None or event.task_id != task_id:
                continue
            match event:
                case PermissionRequested():
                    engine.runtime.send(
                        ResolvePermission(
                            task_id=event.task_id,
                            permission_request_id=event.permission_request_id,
                            decision=await _answer(terminal, event, workspace),
                        )
                    )
                case ToolCallRequested():
                    terminal.say(f"● {summarize(event.call)}")
                case ToolExecutionFinished() if event.result.error:
                    terminal.say(event.result.error, "yellow", indent=2)
                case ModelCallFailed() if event.will_retry:
                    terminal.say(trying_again(event), "yellow")
                case ModelCallWaiting():
                    terminal.say(waiting(event), "yellow")
                case TaskCompleted():
                    if event.text.strip():
                        terminal.say(event.text, "dim")
                    break
                case TaskFailed():
                    terminal.error(with_hint(event.message, event.provider_error))
                    break
                case TaskCancelled():
                    terminal.say("Stopped.", "yellow")
                    break
                case _:
                    pass
    if task_id is None:
        return None
    return await engine.plans.latest_for_task(task_id)


async def _answer(
    terminal: Terminal, event: PermissionRequested, workspace: Path
) -> PermissionDecision:
    """Only reading a file that may hold secrets can be asked about while planning."""
    if terminal.interactive:
        return await ask_permission(terminal, event.call, workspace, event.permissions)
    if Permission.FILESYSTEM_SENSITIVE in event.permissions:
        terminal.say("That file may hold secrets, so it can only be read in a terminal.", "yellow")
    return PermissionDecision.DENY
