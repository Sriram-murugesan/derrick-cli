"""The only path from a model's request to a running tool."""

import asyncio
import json
import logging
from collections.abc import Coroutine, Sequence
from time import monotonic
from typing import Any

from pydantic import ValidationError

from derrick_engine.checkpoints import Checkpoint, CheckpointError, Checkpoints
from derrick_engine.config import PermissionRule
from derrick_engine.contracts import (
    AgentTask,
    ExecutionResult,
    ExecutionStatus,
    InvalidToolArgumentsError,
    Permission,
    ToolCall,
    ToolCallContext,
    ToolDefinition,
)
from derrick_engine.memory import MemoryStore
from derrick_engine.permissions import DecidedBy, PermissionManager
from derrick_engine.plans import PlanStore, StepStore
from derrick_engine.sandbox import Sandbox, Workspace, WorkspaceError, remove_secrets
from derrick_engine.storage import AuditDecision, AuditEntry, AuditLog
from derrick_engine.tools import (
    EditFile,
    FindFiles,
    FinishStep,
    Git,
    InspectRepository,
    ListFiles,
    ReadFile,
    Remember,
    RunCommand,
    SearchFiles,
    SubmitPlan,
    Tool,
    ToolContext,
    ToolError,
    ToolOutput,
    ToolRegistry,
    WriteFile,
)

logger = logging.getLogger(__name__)

MAX_SUBJECT = 200


def create_tools(
    sandbox: Sandbox | None,
    memory: MemoryStore | None = None,
    plans: PlanStore | None = None,
    steps: StepStore | None = None,
) -> ToolRegistry:
    """The built-in tools. Without a sandbox, none that run programs, though looking at a
    project still works, without Git."""
    registry = ToolRegistry(
        [ListFiles(), FindFiles(), ReadFile(), EditFile(), WriteFile(), InspectRepository(sandbox)]
    )
    if sandbox is not None:
        for tool in (SearchFiles(sandbox), Git(sandbox), RunCommand(sandbox)):
            registry.register(tool)
    if memory is not None:
        registry.register(Remember(memory))
    if plans is not None:
        registry.register(SubmitPlan(sandbox, plans))
    if steps is not None:
        registry.register(FinishStep(steps))
    return registry


class ExecutionManager:
    """Implements `ToolExecutor`.

    For each call: find the tool, check the arguments, get permission, record the
    decision, save the files it could change, and only then run it. If the decision can't
    be recorded, or the files saved, it doesn't run.
    """

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        permissions: PermissionManager,
        audit: AuditLog,
        checkpoints: Checkpoints | None = None,
    ) -> None:
        """Without `checkpoints`, nothing can be undone, so the user is always asked."""
        self._registry = registry
        self._permissions = permissions
        self._audit = audit
        self._checkpoints = checkpoints

    def definitions(self, task: AgentTask) -> Sequence[ToolDefinition]:
        return tuple(
            definition
            for tool in self._registry.all
            if self._permissions.rule(task, definition := tool.definition)
            is not PermissionRule.DENY
        )

    async def execute(self, call: ToolCall, context: ToolCallContext) -> ExecutionResult:
        start = monotonic()

        def result(
            status: ExecutionStatus, output: ToolOutput | None = None, error: str | None = None
        ) -> ExecutionResult:
            return ExecutionResult(
                call_id=call.id,
                tool_name=call.name,
                status=status,
                output=remove_secrets(output.text) if output else "",
                truncated=output.truncated if output else False,
                error=remove_secrets(error) if error else None,
                duration_seconds=monotonic() - start,
            )

        task = context.task
        tool = self._registry.get(call.name)
        if tool is None:
            names = ", ".join(d.name for d in self.definitions(task)) or "none"
            missing = f"there is no tool called {call.name!r}. Available: {names}"
            await self._record(task, call, AuditDecision.INVALID, DecidedBy.RULE, missing)
            return result(ExecutionStatus.ERROR, error=missing)
        error: str | None = None
        try:
            values = call.parse_arguments()
            arguments = tool.arguments_type.model_validate(values)
            workspace = await _open(task)
        except InvalidToolArgumentsError as exc:
            error = str(exc)
        except ValidationError as exc:
            error = f"invalid arguments: {_explain(exc)}"
        except WorkspaceError as exc:
            error = f"the workspace cannot be used: {exc}"
        if error is not None:
            await self._record(task, call, AuditDecision.INVALID, DecidedBy.RULE, error)
            return result(ExecutionStatus.ERROR, error=error)

        paths = tool.paths_changed(arguments)
        definition = await _check_scope(task, tool.definition, workspace, paths)
        definition = await self._check_undoable(task, definition, workspace, paths)
        definition = await self._check_sensitive(definition, workspace, tool.paths_read(arguments))
        answer = await self._permissions.authorize(
            task, definition, json.dumps(values, sort_keys=True), context.request_permission
        )
        decision = AuditDecision.ALLOWED if answer.allowed else AuditDecision.DENIED
        entry_id = await self._record(task, call, decision, answer.by, answer.reason or None)
        if not answer.allowed:
            return result(ExecutionStatus.DENIED, error=answer.reason)

        context.started()
        try:
            run = self._run(
                tool,
                arguments,
                ToolContext(workspace, lambda text: context.progress(remove_secrets(text)), task),
                definition,
            )
            if (
                self._checkpoints is None
                or workspace is None
                or paths == ()
                or Permission.FILESYSTEM_IRREVERSIBLE in definition.permissions
            ):
                outcome = result(**await run)
            else:
                checkpoint = Checkpoint(
                    operation_id=entry_id,
                    task_id=task.id,
                    session_id=task.session_id,
                    workspace=workspace.root,
                    tool=tool.name,
                    subject=remove_secrets(tool.subject(arguments))[:MAX_SUBJECT],
                    whole=paths is None,
                )
                outcome = result(
                    **await self._run_undoably(run, self._checkpoints, checkpoint, workspace, paths)
                )
        except asyncio.CancelledError:
            outcome = result(ExecutionStatus.CANCELLED, error="the task was stopped")
            await self._audit.record_result(entry_id, outcome)
            raise
        await self._audit.record_result(entry_id, outcome)
        return outcome

    async def _check_sensitive(
        self, definition: ToolDefinition, workspace: Workspace | None, paths: Sequence[str]
    ) -> ToolDefinition:
        """Reading a file that may hold secrets needs another permission."""
        if workspace is None or not paths:
            return definition
        if not any(await asyncio.to_thread(lambda: [workspace.is_sensitive(p) for p in paths])):
            return definition
        needed = definition.permissions | {Permission.FILESYSTEM_SENSITIVE}
        return definition.model_copy(update={"permissions": needed})

    async def _check_undoable(
        self,
        task: AgentTask,
        definition: ToolDefinition,
        workspace: Workspace | None,
        paths: Sequence[str] | None,
    ) -> ToolDefinition:
        """If a call couldn't be undone, it needs another permission."""
        if workspace is None or paths == ():
            return definition
        if self._permissions.rule(task, definition) is PermissionRule.DENY:
            return definition  # it won't run anyway
        if self._checkpoints is not None:
            problem = await self._checkpoints.problem(workspace, paths)
            if problem is None:
                return definition
            logger.warning("%s can't be undone: %s", definition.name, problem)
        needed = definition.permissions | {Permission.FILESYSTEM_IRREVERSIBLE}
        return definition.model_copy(update={"permissions": needed})

    async def _run_undoably(
        self,
        run: Coroutine[Any, Any, dict[str, Any]],
        checkpoints: Checkpoints,
        checkpoint: Checkpoint,
        workspace: Workspace,
        paths: Sequence[str] | None,
    ) -> dict[str, Any]:
        try:
            async with checkpoints.lock(workspace):
                try:
                    await checkpoints.begin(checkpoint, workspace, paths)
                except WorkspaceError as exc:
                    return {"status": ExecutionStatus.ERROR, "error": str(exc)}
                except CheckpointError as exc:
                    error = f"not run, because it couldn't be undone: {exc}"
                    return {"status": ExecutionStatus.ERROR, "error": error}
                interrupted = True
                try:
                    outcome = await run
                    interrupted = outcome["status"] is ExecutionStatus.TIMED_OUT
                    return outcome
                finally:
                    await _finish(
                        checkpoints.finish(checkpoint, workspace, interrupted=interrupted)
                    )
        except CheckpointError as exc:  # from locking; the rest are handled above
            return {"status": ExecutionStatus.ERROR, "error": f"not run, because {exc}"}
        finally:
            run.close()  # in case it never started

    async def _run(
        self, tool: Tool[Any], arguments: Any, context: ToolContext, definition: ToolDefinition
    ) -> dict[str, Any]:
        seconds = definition.timeout_seconds
        try:
            async with asyncio.timeout(seconds) as deadline:
                output = await tool.run(arguments, context)
        except ToolError as exc:
            return {"status": ExecutionStatus.ERROR, "error": str(exc) or "failed"}
        except Exception as exc:
            if isinstance(exc, TimeoutError) and deadline.expired():
                return {
                    "status": ExecutionStatus.TIMED_OUT,
                    "error": f"stopped after {seconds:g} seconds",
                }
            logger.exception("Tool %s failed unexpectedly", definition.name)
            # The exception's own message might contain anything, so isn't shown.
            error = f"internal error: {type(exc).__name__}"
            return {"status": ExecutionStatus.ERROR, "error": error}
        status = ExecutionStatus.ERROR if output.error else ExecutionStatus.SUCCESS
        return {"status": status, "output": output, "error": output.error}

    async def _record(
        self,
        task: AgentTask,
        call: ToolCall,
        decision: AuditDecision,
        by: DecidedBy,
        error: str | None,
    ) -> str:
        entry = AuditEntry(
            task_id=task.id,
            session_id=task.session_id,
            origin=task.origin.value,
            tool=call.name,
            # Not what the model sees, but secrets in it are best kept out of the log.
            arguments=_without_secrets(call.arguments_json),
            decision=decision,
            decided_by=by.value,
            error=remove_secrets(error) if error else None,
        )
        await self._audit.record_decision(entry)
        return entry.id


async def _finish(work: Coroutine[Any, Any, None]) -> None:
    """Wait for something that must finish, even if the task is cancelled."""
    task = asyncio.create_task(work)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        raise


async def _open(task: AgentTask) -> Workspace | None:
    return await asyncio.to_thread(Workspace, task.workspace) if task.workspace else None


def _without_secrets(arguments: str) -> str:
    """Remove secrets from each value, as some are only recognized at the start of a line."""
    try:
        values = json.loads(arguments)
    except (ValueError, RecursionError):
        return remove_secrets(arguments)

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return remove_secrets(value)
        if isinstance(value, dict):
            return {remove_secrets(key): clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return json.dumps(clean(values))


async def _check_scope(
    task: AgentTask,
    definition: ToolDefinition,
    workspace: Workspace | None,
    paths: Sequence[str] | None,
) -> ToolDefinition:
    """Changing a file the step being carried out doesn't name needs a permission never given.

    A command could change anything, so what it changed is checked once the step ends instead.
    """
    if task.step is None or workspace is None or not paths:
        return definition

    def outside() -> bool:
        allowed = set()
        for path in task.step.files if task.step else ():
            try:
                allowed.add(workspace.check_writable(path).as_posix())
            except WorkspaceError:
                continue
        for path in paths:
            try:
                if workspace.check_writable(path).as_posix() not in allowed:
                    return True
            except WorkspaceError:
                return True  # the tool will refuse it anyway
        return False

    if not await asyncio.to_thread(outside):
        return definition
    needed = definition.permissions | {Permission.PLAN_OUT_OF_SCOPE}
    return definition.model_copy(update={"permissions": needed})


def _explain(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, error['loc'])) or 'arguments'}: {error['msg']}"
        for error in exc.errors(include_url=False, include_input=False)
    )
