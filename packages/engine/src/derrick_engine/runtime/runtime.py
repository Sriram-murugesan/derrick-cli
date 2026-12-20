"""Starts, controls and finishes tasks."""

import asyncio
import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Self, assert_never

from derrick_engine.contracts import (
    AgentCommand,
    AgentTask,
    CancelTask,
    FailureReason,
    ProviderError,
    ResolvePermission,
    StartTask,
    TaskOrigin,
    TaskPurpose,
    ToolExecutor,
)
from derrick_engine.events import EventBus, Subscription
from derrick_engine.instructions import InstructionError
from derrick_engine.memory import MemoryProblem, MemoryStore
from derrick_engine.providers import ModelRouter
from derrick_engine.runtime.run import TaskRun, TaskStoppedError
from derrick_engine.sandbox import remove_secrets
from derrick_engine.sessions import Session, SessionError, SessionStore

logger = logging.getLogger(__name__)


class CommandError(Exception):
    """A command could not be carried out. The message is safe to show."""


class AgentRuntime:
    """Carries out commands from one interface, reporting progress as events.

    Use as an async context manager, or call `aclose`. Must be used from one event loop.
    """

    def __init__(
        self,
        *,
        models: ModelRouter,
        tools: ToolExecutor,
        origin: TaskOrigin,
        sessions: SessionStore | None = None,
        is_approved: Callable[[Path, str], bool] = lambda workspace, text: False,
        memory: MemoryStore | None = None,
        user_directory: Path | None = None,
    ) -> None:
        """
        `origin` is the interface this process serves. Without `sessions`, conversations
        are forgotten at the end. `is_approved` says whether the user has approved the text
        of a workspace's instructions, so that they may be followed.
        `user_directory` holds the user's own, and defaults to the config directory.
        """
        self._models = models
        self._tools = tools
        self._origin = origin
        self._store = sessions
        self._is_approved = is_approved
        self._memory = memory
        self._user_directory = user_directory
        self._bus = EventBus()
        self._runs: dict[str, TaskRun] = {}
        self._handles: dict[str, asyncio.Task[str]] = {}
        self._sessions: dict[str, Session] = {}
        self._closed = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Cancel every task and end every subscription."""
        self._closed = True
        handles = tuple(self._handles.values())
        for handle in handles:
            handle.cancel()
        await asyncio.gather(*handles, return_exceptions=True)
        for session in self._sessions.values():
            await session.finish_saving()
        self._bus.close()

    def subscribe(self) -> Subscription:
        """Receive events from now on. Subscribe before starting a task."""
        return self._bus.subscribe()

    @property
    def active_tasks(self) -> tuple[AgentTask, ...]:
        return tuple(run.task for run in self._runs.values())

    def send(self, command: AgentCommand) -> None:
        """Carry out a command, or raise `CommandError`.

        Returns at once. What happens next is reported by events.
        """
        if self._closed:
            raise CommandError("the runtime is closed")
        match command:
            case StartTask():
                self._start(command)
            case CancelTask():
                self._run(command.task_id)
                self._handles[command.task_id].cancel()
            case ResolvePermission():
                run = self._run(command.task_id)
                if not run.resolve_permission(command.permission_request_id, command.decision):
                    raise CommandError("that permission request is not waiting for an answer")
            case _:
                assert_never(command)

    def _run(self, task_id: str) -> TaskRun:
        try:
            return self._runs[task_id]
        except KeyError:
            raise CommandError("no such task is running") from None

    def _start(self, command: StartTask) -> None:
        if any(task.session_id == command.session_id for task in self.active_tasks):
            raise CommandError("this session is already running a task")
        if self._origin is TaskOrigin.BROWSER and command.workspace is not None:
            raise CommandError("browser tasks cannot use a workspace")
        if command.purpose is TaskPurpose.PLAN and command.workspace is None:
            raise CommandError("a plan needs a workspace to look at")
        if command.purpose is TaskPurpose.EXECUTE and (
            command.workspace is None or command.step is None
        ):
            raise CommandError("carrying out a step needs a workspace and the step")
        if command.purpose is not TaskPurpose.EXECUTE and command.step is not None:
            raise CommandError("only a task carrying out a plan's step has a step")

        task = AgentTask(
            session_id=command.session_id,
            # The user may paste a key by mistake. It would be saved, and sent to the provider.
            prompt=remove_secrets(command.prompt),
            model=command.model,
            origin=self._origin,
            workspace=command.workspace,
            limits=command.limits,
            purpose=command.purpose,
            step=command.step,
        )
        run = TaskRun(
            task,
            models=self._models,
            tools=self._tools,
            publish=self._bus.publish,
            is_approved=self._is_approved,
            memory=self._memory,
            user_directory=self._user_directory,
        )
        self._runs[task.id] = run
        run.begin(command.request_id)
        handle = asyncio.create_task(self._carry_out(run), name=f"derrick-{task.id}")
        self._handles[task.id] = handle
        # A callback, so that a task always gets a final event, even if it is cancelled
        # before its first step.
        handle.add_done_callback(partial(self._finish, run))

    async def _carry_out(self, run: TaskRun) -> str:
        session_id = run.task.session_id
        session = self._sessions.get(session_id)
        if session is None:
            session = await Session.open(session_id, self._store, run.task.workspace)
            self._sessions[session_id] = session
        try:
            return await run.execute(session.conversation, save=session.save)
        finally:
            session.conversation.end_task()
            await session.save()

    def _finish(self, run: TaskRun, handle: asyncio.Task[str]) -> None:
        del self._runs[run.task.id], self._handles[run.task.id]
        if handle.cancelled():
            run.end_cancelled()
            return
        match handle.exception():
            case None:
                run.end_completed(handle.result())
            case TaskStoppedError() as error:
                run.end_failed(error.reason, str(error))
            case ProviderError() as error:
                run.end_failed(FailureReason.PROVIDER_ERROR, str(error), error.kind)
            case InstructionError() as error:
                run.end_failed(FailureReason.INSTRUCTIONS, str(error))
            case MemoryProblem() as error:
                run.end_failed(FailureReason.INSTRUCTIONS, str(error))
            case SessionError() as error:
                run.end_failed(FailureReason.SESSION, str(error))
            case error:
                logger.error("Task %s failed unexpectedly", run.task.id, exc_info=error)
                # The exception's own message might contain anything, so isn't shown.
                run.end_failed(
                    FailureReason.INTERNAL_ERROR, f"internal error: {type(error).__name__}"
                )
