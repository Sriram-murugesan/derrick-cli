"""The agent loop."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from time import monotonic
from typing import Any

from derrick_engine.context import NO_SUMMARY, ContextWindow, Conversation
from derrick_engine.contracts import (
    AgentEvent,
    AgentTask,
    ContextShortened,
    ExecutionResult,
    ExecutionStatus,
    FailureReason,
    FinishReason,
    ModelCallCompleted,
    ModelCallFailed,
    ModelCallWaiting,
    ModelRequest,
    ModelResponse,
    ModelTextDelta,
    Permission,
    PermissionDecision,
    PermissionRequested,
    PermissionResolved,
    ProviderError,
    ProviderErrorKind,
    SystemMessage,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskPurpose,
    TaskStarted,
    TaskStatus,
    TextDelta,
    ToolCall,
    ToolCallRequested,
    ToolDefinition,
    ToolExecutionFinished,
    ToolExecutionProgress,
    ToolExecutionStarted,
    ToolExecutor,
    UserMessage,
    new_id,
)
from derrick_engine.instructions import load_summary_instructions, load_system_message
from derrick_engine.memory import MemoryStore
from derrick_engine.providers import ModelRouter, RetryWait
from derrick_engine.sandbox import remove_secrets

# How many times in a row to try again when a model produces something unusable.
MAX_MODEL_MISTAKES = 2
# How many times in a row to try with less, when a model says it was sent too much.
MAX_SHRINKS = 3

EMPTY_RESPONSE = "the model gave an empty response"
# Said to the model after an answer that couldn't be used, so the next try isn't the same.
# Derrick's own words: the provider's message is untrusted, so it is never passed on.
EMPTY_FEEDBACK = (
    "Derrick note: your last answer was empty. Either call one of the tools or answer in text."
)
INVALID_FEEDBACK = (
    "Derrick note: your last answer couldn't be used, because it wasn't a valid tool call. "
    "To call a tool, give its arguments as one valid JSON object that matches the tool's "
    "parameters, with nothing before or after it, and use only the tools you were given. "
    "Otherwise, answer in plain text."
)

# A planning model may write its plan as text, which isn't kept. It is reminded this many times.
MAX_PLAN_REMINDERS = 1
SUBMIT_PLAN = "submit_plan"
PLAN_AS_TEXT = "the model wrote its plan as text instead of submitting it"
PLAN_FEEDBACK = (
    "Derrick note: a plan written as text isn't kept, and you haven't submitted one. Submit the "
    f"plan by calling `{SUBMIT_PLAN}`, then tell the user about it in a few sentences."
)


class TaskStoppedError(Exception):
    """A task reached a limit or otherwise could not continue."""

    def __init__(self, reason: FailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class TaskRun:
    """One task, from start to finish."""

    def __init__(
        self,
        task: AgentTask,
        *,
        models: ModelRouter,
        tools: ToolExecutor,
        publish: Callable[[AgentEvent], None],
        is_approved: Callable[[Path, str], bool],
        memory: MemoryStore | None,
        user_directory: Path | None,
    ) -> None:
        self.task = task
        self._models = models
        self._tools = tools
        self._publish = publish
        self._is_approved = is_approved
        self._memory = memory
        self._user_directory = user_directory
        self._sequence = 0
        self._permission_requests: dict[str, asyncio.Future[PermissionDecision]] = {}

    # Starting and ending. These never wait, so cannot be interrupted.

    def begin(self, request_id: str) -> None:
        self.emit(TaskStarted, request_id=request_id)
        self._set_status(TaskStatus.RUNNING)

    def end_completed(self, text: str) -> None:
        self._end(TaskStatus.COMPLETED, TaskCompleted, text=text)

    def end_failed(
        self, reason: FailureReason, message: str, kind: ProviderErrorKind | None = None
    ) -> None:
        self._end(
            TaskStatus.FAILED, TaskFailed, reason=reason, message=message, provider_error=kind
        )

    def end_cancelled(self) -> None:
        self._end(TaskStatus.CANCELLED, TaskCancelled)

    def _end(self, status: TaskStatus, event: type[AgentEvent], **fields: Any) -> None:
        self.emit(event, **fields)
        self._set_status(status)

    def _set_status(self, status: TaskStatus) -> None:
        self.task = self.task.with_status(status)

    def emit(self, event: type[AgentEvent], **fields: Any) -> None:
        if self.task.status.is_terminal:
            return  # a tool left something running that is still reporting
        self._publish(event(task_id=self.task.id, sequence=self._sequence, **fields))
        self._sequence += 1

    # The loop.

    async def execute(
        self, conversation: Conversation, *, save: Callable[[], Awaitable[None]]
    ) -> str:
        """Run the task and return the model's answer.

        `save` is called during the task, so that less is lost if Derrick is killed.
        """
        self._conversation = conversation
        conversation.add_prompt(self.task.prompt)
        seconds = self.task.limits.timeout_seconds
        try:
            async with asyncio.timeout(seconds) as deadline:
                return await self._loop(save)
        except TimeoutError:
            if not deadline.expired():
                raise
            raise TaskStoppedError(
                FailureReason.TIMEOUT, f"stopped after {seconds:g} seconds"
            ) from None

    async def _loop(self, save: Callable[[], Awaitable[None]]) -> str:
        workspace = self.task.workspace
        system = await asyncio.to_thread(
            load_system_message,
            workspace,
            is_approved=lambda text: workspace is not None and self._is_approved(workspace, text),
            user_directory=self._user_directory,
            memories=[memory.text for memory in await self._memory.list(workspace)]
            if self._memory and workspace
            else (),
            purpose=self.task.purpose,
        )
        tools = tuple(self._tools.definitions(self.task))
        model = self.task.model
        window = ContextWindow(await self._models.capabilities(model.provider, model.model), tools)
        limit = self.task.limits.max_iterations
        mistakes = shrinks = reminders = 0
        submitted = False
        feedback: UserMessage | None = None
        for iteration in range(1, limit + 1):
            if await window.fit(system, self._conversation, self._summarize):
                self.emit(ContextShortened)
            try:
                response = await self._call_model(iteration, system, tools, window, feedback)
            except ProviderError as error:
                will_retry = False
                if error.kind is ProviderErrorKind.INVALID_RESPONSE:
                    mistakes += 1
                    will_retry = mistakes <= MAX_MODEL_MISTAKES and iteration < limit
                    feedback = UserMessage(
                        content=EMPTY_FEEDBACK if str(error) == EMPTY_RESPONSE else INVALID_FEEDBACK
                    )
                elif error.kind is ProviderErrorKind.CONTEXT_TOO_LONG:
                    shrinks += 1
                    will_retry = shrinks <= MAX_SHRINKS and iteration < limit
                    window.shrink()
                self.emit(
                    ModelCallFailed,
                    iteration=iteration,
                    message=str(error),
                    will_retry=will_retry,
                    kind=error.kind,
                )
                if not will_retry:
                    raise
                continue
            mistakes = shrinks = 0
            feedback = None

            calls = self._conversation.add_response(response)
            if response.finish_reason is FinishReason.CONTENT_FILTER:
                raise TaskStoppedError(
                    FailureReason.CONTENT_FILTER, "the provider blocked the model's response"
                )
            if not calls:
                if response.finish_reason is FinishReason.LENGTH:
                    raise TaskStoppedError(
                        FailureReason.OUTPUT_LIMIT, "the model's answer was too long"
                    )
                remind = reminders < MAX_PLAN_REMINDERS and iteration < limit
                if remind and self._must_submit(submitted):
                    reminders += 1
                    feedback = UserMessage(content=PLAN_FEEDBACK)
                    self.emit(
                        ModelCallFailed,
                        iteration=iteration,
                        message=PLAN_AS_TEXT,
                        will_retry=True,
                        kind=ProviderErrorKind.INVALID_RESPONSE,
                    )
                    continue
                return response.text
            submitted = submitted or any(call.name == SUBMIT_PLAN for call in calls)
            if iteration == limit:
                break  # the model would never see the results, so don't run the tools
            cut_off = response.finish_reason is FinishReason.LENGTH
            for call in calls:
                await self._handle_call(call, cut_off=cut_off)
            await save()
        raise TaskStoppedError(
            FailureReason.ITERATION_LIMIT, f"stopped after {limit} calls to the model"
        )

    def _must_submit(self, submitted: bool) -> bool:
        """Whether a planning task is ending without ever having submitted a plan."""
        return self.task.purpose is TaskPurpose.PLAN and not submitted

    async def _call_model(
        self,
        iteration: int,
        system: SystemMessage,
        tools: Sequence[ToolDefinition],
        window: ContextWindow,
        feedback: UserMessage | None = None,
    ) -> ModelResponse:
        """Call the model once, retrying only what the router does.

        `feedback` is sent after the conversation but never added to it: it is only about
        the answer that couldn't be used, which isn't in the conversation either.
        """
        request = ModelRequest(
            model=self.task.model.model,
            messages=(system, *self._conversation.visible, *([feedback] if feedback else [])),
            tools=tuple(tools),
        )
        window.prepare(request.messages)
        response: ModelResponse | None = None

        def waiting(wait: RetryWait) -> None:
            self.emit(
                ModelCallWaiting,
                iteration=iteration,
                seconds=wait.seconds,
                attempt=wait.attempt,
                max_attempts=wait.max_attempts,
                reason=wait.error.kind,
            )

        stream = self._models.stream(self.task.model.provider, request, on_wait=waiting)
        async with aclosing(stream) as items:
            async for item in items:
                if isinstance(item, ModelTextDelta):
                    self.emit(TextDelta, text=item.text)
                else:
                    response = item.response
        assert response is not None, "the router guarantees a response"  # noqa: S101
        window.learn(response.usage)
        finished = response.finish_reason in (FinishReason.STOP, FinishReason.TOOL_CALLS)
        finished = finished or response.finish_reason is FinishReason.UNKNOWN
        if finished and not response.tool_calls and not response.text.strip():
            raise ProviderError(ProviderErrorKind.INVALID_RESPONSE, EMPTY_RESPONSE)
        self.emit(ModelCallCompleted, iteration=iteration, usage=response.usage)
        # Before it's saved or shown as the answer. Streamed text can't be cleaned, as a
        # secret may be split between pieces, but the model is never shown a recognized one.
        return response.model_copy(update={"text": remove_secrets(response.text)})

    async def _summarize(self, transcript: str) -> str:
        """Have the model summarize, or say that it couldn't."""
        request = ModelRequest(
            model=self.task.model.model,
            messages=(load_summary_instructions(), UserMessage(content=transcript)),
        )
        text = ""
        try:
            async with aclosing(self._models.stream(self.task.model.provider, request)) as items:
                async for item in items:
                    if not isinstance(item, ModelTextDelta):
                        text = item.response.text
        except ProviderError:
            return NO_SUMMARY  # if it matters, the next call will fail too
        return text

    async def _handle_call(self, call: ToolCall, *, cut_off: bool) -> None:
        self.emit(ToolCallRequested, call=call)
        start = monotonic()

        def failed(status: ExecutionStatus, error: str) -> ExecutionResult:
            return ExecutionResult(
                call_id=call.id,
                tool_name=call.name,
                status=status,
                error=error,
                duration_seconds=monotonic() - start,
            )

        if cut_off:
            # Its arguments may be incomplete, yet still look valid.
            result = failed(
                ExecutionStatus.ERROR,
                "not run, because your response was too long and was cut off. "
                "Try again in smaller steps",
            )
        else:
            try:
                result = await self._tools.execute(call, _CallContext(self, call))
                if result.call_id != call.id:
                    raise RuntimeError("the tool executor returned a different call's result")
            except asyncio.CancelledError:
                result = failed(ExecutionStatus.CANCELLED, "the task was stopped")
                self._record(result)
                raise
            except Exception:
                self._record(failed(ExecutionStatus.ERROR, "internal error"))
                raise
        self._record(result)
        _stop_if_cancelled()

    def _record(self, result: ExecutionResult) -> None:
        self._conversation.add_result(result)
        self.emit(ToolExecutionFinished, result=result)

    # Permission.

    async def request_permission(
        self, call: ToolCall, permissions: frozenset[Permission]
    ) -> PermissionDecision:
        request_id = new_id()
        answer: asyncio.Future[PermissionDecision] = asyncio.get_running_loop().create_future()
        self._permission_requests[request_id] = answer
        self._set_status(TaskStatus.WAITING_FOR_PERMISSION)
        self.emit(
            PermissionRequested,
            permission_request_id=request_id,
            call=call,
            permissions=permissions,
        )
        try:
            decision = await answer
        finally:
            del self._permission_requests[request_id]
        self._set_status(TaskStatus.RUNNING)
        self.emit(PermissionResolved, permission_request_id=request_id, decision=decision)
        return decision

    def resolve_permission(self, request_id: str, decision: PermissionDecision) -> bool:
        """Answer a request, returning whether it was waiting for an answer."""
        answer = self._permission_requests.get(request_id)
        if answer is None or answer.done():
            return False
        answer.set_result(decision)
        return True


class _CallContext:
    """Implements `ToolCallContext`."""

    def __init__(self, run: TaskRun, call: ToolCall) -> None:
        self._run = run
        self._call = call

    @property
    def task(self) -> AgentTask:
        return self._run.task

    def started(self) -> None:
        self._run.emit(ToolExecutionStarted, call_id=self._call.id)

    def progress(self, output: str) -> None:
        self._run.emit(ToolExecutionProgress, call_id=self._call.id, output=output)

    async def request_permission(self, permissions: frozenset[Permission]) -> PermissionDecision:
        return await self._run.request_permission(self._call, permissions)


def _stop_if_cancelled() -> None:
    """Stop if a badly written tool ignored a request to."""
    task = asyncio.current_task()
    if task and task.cancelling():
        raise asyncio.CancelledError
