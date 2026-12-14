"""Carrying out an approved plan, one step at a time.

Each step is a task of its own, which may change only the files the step names; every change still
needs permission as usual, and can be undone. Afterwards Derrick works out from the checkpoints what
the step really changed. Changes to files the step doesn't name are kept, but nothing else runs
until the user has looked at them and decided. Only the user decides whether a step is done, and
what happens after one fails: nothing here is offered to a model.
"""

import asyncio
import fcntl
import hashlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from derrick_engine.checkpoints import Checkpoints
from derrick_engine.contracts import (
    MAX_PATHS_KEPT,
    MAX_STEP_FAILURES,
    AgentEvent,
    CancelTask,
    ExecutionStatus,
    FailureReason,
    ModelRef,
    PermissionDecision,
    PermissionRequested,
    Plan,
    PlanStatus,
    PlanStepDraft,
    ResolvePermission,
    StartTask,
    StepOutcome,
    StepRun,
    StepScope,
    StepStatus,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskPurpose,
    TaskStarted,
    ToolExecutionFinished,
    new_id,
    utc_now,
)
from derrick_engine.plans import PlanError, PlanStore, StepStore
from derrick_engine.repository import inspect
from derrick_engine.runtime import AgentRuntime, CommandError
from derrick_engine.sandbox import Sandbox, Workspace, WorkspaceError
from derrick_engine.storage import data_dir

type Answer = Callable[[PermissionRequested], Awaitable[PermissionDecision]]
"""Asks the user about a change. The runner never decides that itself."""
type Watch = Callable[[AgentEvent], None]
type Clock = Callable[[], datetime]

_WAITING = frozenset({StepStatus.PENDING, StepStatus.READY})
_FINISHED = frozenset({StepStatus.DONE, StepStatus.SKIPPED})
# Failures of Derrick or the provider, not the model's attempt, so they don't count.
_NOT_THE_MODELS_FAULT = frozenset(
    {
        FailureReason.PROVIDER_ERROR,
        FailureReason.INSTRUCTIONS,
        FailureReason.SESSION,
        FailureReason.INTERNAL_ERROR,
        FailureReason.CONTENT_FILTER,
    }
)


class RunError(Exception):
    """Carrying out a plan can't go on. The message is safe to show."""


class Decision(StrEnum):
    """What the user decides about a step."""

    CONFIRM = "confirm"
    """It is done."""
    NOT_DONE = "not_done"
    """It isn't done, though the model said so. Counts as a failed attempt."""
    ACCEPT_CHANGES = "accept_changes"
    """Keep the changes it made to files it doesn't name, having looked at them."""
    RETRY = "retry"
    SKIP = "skip"
    STOP = "stop"
    """Stop carrying out the plan. Nothing is undone."""


@dataclass(frozen=True)
class Progress:
    plan: Plan
    steps: list[StepRun]
    warnings: tuple[str, ...] = ()

    @property
    def next_step(self) -> StepRun | None:
        """The step that would run next, if nothing needs deciding first."""
        return next((run for run in self.steps if run.status in _WAITING), None)


@dataclass
class _Attempt:
    task_id: str | None = None
    ended: str = "interrupted"
    """completed, failed, cancelled or interrupted."""
    reason: FailureReason | None = None
    message: str = ""
    refused: int = 0
    events: list[AgentEvent] = field(default_factory=list)


class PlanRunner:
    def __init__(
        self,
        *,
        runtime: AgentRuntime,
        plans: PlanStore,
        steps: StepStore,
        checkpoints: Checkpoints,
        sandbox: Sandbox | None,
        clock: Clock = utc_now,
        lock_directory: Path | None = None,
    ) -> None:
        self._runtime = runtime
        self._plans = plans
        self._steps = steps
        self._checkpoints = checkpoints
        self._sandbox = sandbox
        self._clock = clock
        self._lock_directory = lock_directory

    async def progress(self, plan_id: str) -> Progress:
        """Where carrying out a plan has got to. Changes nothing."""
        plan = await self._get(plan_id)
        return Progress(plan, await self._steps.steps(plan.id))

    async def start(self, plan_id: str) -> Progress:
        """Begin carrying out an approved plan, or carry on with one already begun.

        Refused if the project has changed since the plan was made, in a way that matters.
        """
        async with self._locked(plan_id) as plan:
            return await self._start(plan)

    async def run_step(
        self, plan_id: str, *, model: ModelRef, answer: Answer, watch: Watch | None = None
    ) -> StepRun:
        """Carry out the next step, and return how it went.

        Refused while an earlier step needs the user to decide something. `answer` is asked about
        each change that needs permission.
        """
        async with self._locked(plan_id) as plan:
            progress = await self._start(plan)
            plan = progress.plan
            run = _next(progress.steps)
            step = _step(plan, run.step_id)
            now = self._clock()
            ready = (
                run if run.status is StepStatus.READY else run.with_status(StepStatus.READY, now)
            )
            running = ready.with_status(
                StepStatus.RUNNING,
                now,
                attempts=run.attempts + 1,
                session_id=new_id(),
                report=None,
                out_of_scope=(),
                note=None,
            )
            await self._change(run, running)
            attempt = _Attempt()
            try:
                await self._follow(
                    plan, progress.steps, step, running, model, answer, watch, attempt
                )
            finally:
                # Even if cancelled: what it changed must be recorded, or it could go unnoticed.
                settled = asyncio.ensure_future(self._settle(plan, step, running, attempt))
                try:
                    result = await asyncio.shield(settled)
                except asyncio.CancelledError:
                    await settled
                    raise
            return result

    async def decide(self, plan_id: str, step_id: str, decision: Decision) -> Progress:
        """Carry out the user's decision about a step. Never offered to a model."""
        async with self._locked(plan_id) as plan:
            if plan.status is not PlanStatus.IN_PROGRESS:
                raise RunError(f"the plan is {plan.status.value}, not being carried out")
            runs = await self._steps.steps(plan.id)
            found = [run for run in runs if run.step_id == step_id]
            if not found:
                raise RunError(f"the plan has no step {step_id!r}")
            (run,) = found
            now = self._clock()
            if decision is Decision.STOP:
                stopped = [
                    r.with_status(StepStatus.CANCELLED, now)
                    for r in runs
                    if not r.status.is_terminal
                ]
                ended = await self._finish(plan.id, PlanStatus.CANCELLED, stopped)
                return Progress(ended, await self._steps.steps(plan.id))
            changed = await self._change(run, _decide(run, decision, now))
            runs = [changed if r.step_id == step_id else r for r in runs]
            if all(r.status in _FINISHED for r in runs):
                plan = await self._finish(plan.id, PlanStatus.COMPLETED)
            return Progress(plan, runs)

    # Carrying out a step.

    async def _follow(
        self,
        plan: Plan,
        runs: list[StepRun],
        step: PlanStepDraft,
        run: StepRun,
        model: ModelRef,
        answer: Answer,
        watch: Watch | None,
        attempt: _Attempt,
    ) -> None:
        assert run.session_id is not None  # noqa: S101 - set when it started running
        request_id = new_id()
        scope = StepScope(
            plan_id=plan.id, step_id=step.id, files=frozenset(f.path for f in step.files)
        )
        with self._runtime.subscribe() as events:
            try:
                self._runtime.send(
                    StartTask(
                        request_id=request_id,
                        session_id=run.session_id,
                        prompt=_prompt(plan, runs, step),
                        model=model,
                        workspace=plan.workspace,
                        purpose=TaskPurpose.EXECUTE,
                        step=scope,
                    )
                )
            except CommandError as exc:
                attempt.ended, attempt.reason = "failed", FailureReason.INTERNAL_ERROR
                attempt.message = str(exc)
                return
            try:
                async for event in events:
                    if isinstance(event, TaskStarted) and event.request_id == request_id:
                        attempt.task_id = event.task_id
                    if attempt.task_id is None or event.task_id != attempt.task_id:
                        continue
                    if watch is not None:
                        watch(event)
                    match event:
                        case PermissionRequested():
                            await self._ask(event, answer)
                        case ToolExecutionFinished() if (
                            event.result.status is ExecutionStatus.DENIED
                        ):
                            attempt.refused += 1
                        case TaskCompleted():
                            attempt.ended = "completed"
                            return
                        case TaskFailed():
                            attempt.ended, attempt.reason = "failed", event.reason
                            attempt.message = event.message
                            return
                        case TaskCancelled():
                            attempt.ended = "cancelled"
                            return
                        case _:
                            pass
            except asyncio.CancelledError:
                if attempt.task_id is not None:
                    with suppress(CommandError):
                        self._runtime.send(CancelTask(task_id=attempt.task_id))
                attempt.ended = "cancelled"
                raise

    async def _ask(self, event: PermissionRequested, answer: Answer) -> None:
        try:
            decision = await answer(event)
        except Exception:
            decision = PermissionDecision.DENY  # if it can't be asked, it isn't allowed
        with suppress(CommandError):  # the task may have ended meanwhile
            self._runtime.send(
                ResolvePermission(
                    task_id=event.task_id,
                    permission_request_id=event.permission_request_id,
                    decision=decision,
                )
            )

    async def _settle(
        self, plan: Plan, step: PlanStepDraft, run: StepRun, attempt: _Attempt
    ) -> StepRun:
        """Record how an attempt went, and everything it changed."""
        assert run.session_id is not None  # noqa: S101 - set when it started running
        if attempt.ended in {"cancelled", "interrupted"} and attempt.task_id is not None:
            await self._wait_for_end(attempt.task_id)
        current = next(r for r in await self._steps.steps(plan.id) if r.step_id == run.step_id)
        changed, complete, outside = await self._changes(plan, step, run.session_id)
        everything = sorted(set(current.changed) | set(changed))
        status, note, failed = _judge(current, attempt, outside, complete)
        if outside:
            more = len(outside) - MAX_PATHS_KEPT
            note = f"it changed {len(outside)} file(s) the step doesn't name" + (
                f", including {more} not listed" if more > 0 else ""
            )
        settled = current.with_status(
            status,
            self._clock(),
            failures=current.failures + failed,
            changed=tuple(everything[:MAX_PATHS_KEPT]),
            more_changed=max(0, len(everything) - MAX_PATHS_KEPT),
            out_of_scope=tuple(outside[:MAX_PATHS_KEPT]),
            note=note,
        )
        return await self._change(current, settled)

    async def _wait_for_end(self, task_id: str) -> None:
        """A cancelled task records what its last operation changed as it stops."""
        for _ in range(200):
            if all(task.id != task_id for task in self._runtime.active_tasks):
                return
            await asyncio.sleep(0.05)

    async def _changes(
        self, plan: Plan, step: PlanStepDraft, session_id: str
    ) -> tuple[list[str], bool, list[str]]:
        """What an attempt changed, whether that is everything, and which the step doesn't name."""
        try:
            workspace = Workspace(plan.workspace)
        except WorkspaceError as exc:
            raise RunError(f"the project can't be used: {exc}") from None
        changed, complete = await self._checkpoints.changed_in(session_id, workspace)
        named = _real(workspace, (f.path for f in step.files))
        outside = [path for path in changed if path not in named]
        return changed, complete, outside

    # Before a step.

    async def _start(self, plan: Plan) -> Progress:
        if plan.status not in {PlanStatus.APPROVED, PlanStatus.IN_PROGRESS}:
            raise RunError(f"the plan is {plan.status.value}, so it can't be carried out")
        runs = await self._steps.steps(plan.id)
        runs = [await self._recover(plan, run) for run in runs]
        warnings = await self._check_project(plan, runs)
        try:
            plan, runs = await self._steps.start(plan.id)
        except PlanError as exc:
            raise RunError(str(exc)) from None
        return Progress(plan, runs, warnings)

    async def _recover(self, plan: Plan, run: StepRun) -> StepRun:
        """A step left running when Derrick stopped is recorded as interrupted."""
        if run.status is not StepStatus.RUNNING:
            return run
        if any(task.session_id == run.session_id for task in self._runtime.active_tasks):
            raise RunError(f"step {run.step_id} is being carried out")
        return await self._settle(plan, _step(plan, run.step_id), run, _Attempt())

    async def _check_project(self, plan: Plan, runs: list[StepRun]) -> tuple[str, ...]:
        """Refuse if the project changed since the plan was made, other than by its steps."""
        if plan.git is None:
            return (
                "Git wasn't used when this plan was made, so changes made to the project since "
                "can't be noticed.",
            )
        try:
            profile = await inspect(Workspace(plan.workspace), self._sandbox)
        except WorkspaceError as exc:
            raise RunError(f"the project can't be used: {exc}") from None
        git = profile.facts.git
        if git is None:
            raise RunError(
                "Git can't be used now, though it was when the plan was made, so it isn't known "
                "whether the project has changed since"
            )
        if git.head != plan.git.head:
            raise RunError(
                "the project's latest commit has changed since the plan was made, so the plan "
                "may no longer fit. Make a new one"
            )
        by_steps = {path for run in runs for path in (*run.changed, *run.accepted)}
        planned = {impact.path for step in plan.draft.steps for impact in step.files}
        changed = sorted((git.dirty - plan.git.dirty - by_steps) & planned)
        if changed:
            raise RunError(
                "files the plan changes were changed by something else since it was made: "
                + ", ".join(changed[:10])
                + (f" and {len(changed) - 10} more" if len(changed) > 10 else "")
                + ". Make a new plan"
            )
        return ()

    # Keeping track.

    async def _get(self, plan_id: str) -> Plan:
        try:
            return await self._plans.get(plan_id)
        except PlanError as exc:
            raise RunError(str(exc)) from None

    async def _change(self, old: StepRun, new: StepRun) -> StepRun:
        try:
            return await self._steps.change(old, new)
        except PlanError as exc:
            raise RunError(str(exc)) from None

    async def _finish(
        self, plan_id: str, status: PlanStatus, steps: Iterable[StepRun] = ()
    ) -> Plan:
        try:
            return await self._steps.finish(plan_id, status, list(steps))
        except PlanError as exc:
            raise RunError(str(exc)) from None

    @asynccontextmanager
    async def _locked(self, plan_id: str) -> AsyncIterator[Plan]:
        """Keep other Derrick processes from carrying out the same plan at the same time."""
        plan = await self._get(plan_id)
        directory = self._lock_directory or data_dir() / "locks"
        name = "plan-" + hashlib.sha256(plan.id.encode()).hexdigest()
        try:
            descriptor = await asyncio.to_thread(_open_lock, directory / name)
        except OSError as exc:
            raise RunError(
                f"the plan couldn't be locked: {exc.strerror or type(exc).__name__}"
            ) from None
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RunError("another Derrick is carrying out this plan") from None
            yield await self._get(plan.id)  # as it is now that nothing else can change it
        finally:
            os.close(descriptor)


def _open_lock(path: Path) -> int:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.open(path, os.O_CREAT | os.O_RDWR, 0o600)


def _next(runs: list[StepRun]) -> StepRun:
    """The next step to carry out, unless the user must decide something first."""
    for run in runs:
        if run.out_of_scope:
            raise RunError(
                f"step {run.step_id} changed files it doesn't name: "
                + ", ".join(run.out_of_scope[:10])
                + ". Look at them, then keep or undo them, before anything else runs"
            )
        if run.status is StepStatus.VERIFYING:
            raise RunError(f"step {run.step_id} is waiting for you to check it")
        if run.status in {StepStatus.FAILED, StepStatus.BLOCKED}:
            raise RunError(
                f"step {run.step_id} didn't finish ({run.note or run.status.value}). Retry it, "
                "skip it, or stop"
            )
        if run.status is StepStatus.RUNNING:
            raise RunError(f"step {run.step_id} is being carried out")
        if run.status in _WAITING:
            return run
    raise RunError("every step is finished")


def _judge(
    run: StepRun, attempt: _Attempt, outside: list[str], complete: bool
) -> tuple[StepStatus, str | None, int]:
    """The step's new status, why, and whether the attempt counts as a failure.

    Only attempts where the model had its chance and didn't finish count. A refusal, the user
    stopping it, or a failure of Derrick or the provider don't.
    """
    report = run.report
    said_done = report is not None and report.outcome is StepOutcome.DONE
    if outside:
        # Kept for the user to look at. It may still be done, once they accept the changes.
        if said_done and attempt.ended == "completed":
            return StepStatus.VERIFYING, None, 0
        return StepStatus.BLOCKED, None, 0
    if not complete:
        return (
            StepStatus.BLOCKED,
            "not everything it changed is known, because some of its checkpoints expired",
            0,
        )
    match attempt.ended:
        case "cancelled":
            return StepStatus.BLOCKED, "it was stopped before it finished", 0
        case "interrupted":
            return StepStatus.BLOCKED, "Derrick was stopped while it was being carried out", 0
        case "failed" if attempt.reason in _NOT_THE_MODELS_FAULT:
            return StepStatus.BLOCKED, _short(f"it couldn't go on: {attempt.message}"), 0
        case "failed":
            return StepStatus.FAILED, _short(f"it couldn't finish: {attempt.message}"), 1
    if said_done:
        return StepStatus.VERIFYING, None, 0
    if attempt.refused:
        return StepStatus.BLOCKED, "something it needed was refused", 0
    if report is not None:
        return StepStatus.FAILED, "it said the step couldn't be done", 1
    return StepStatus.FAILED, "it stopped without saying how the step went", 1


def _decide(run: StepRun, decision: Decision, now: datetime) -> StepRun:
    """The step after the user's decision, or `RunError` if it can't be made now."""
    unresolved = bool(run.out_of_scope)
    match decision:
        case Decision.ACCEPT_CHANGES:
            if not unresolved:
                raise RunError("there are no changes outside the step to keep")
            return run.with_status(
                run.status,
                now,
                accepted=tuple(dict.fromkeys((*run.accepted, *run.out_of_scope)))[:MAX_PATHS_KEPT],
                out_of_scope=(),
            )
        case _ if unresolved:
            raise RunError(
                "it changed files it doesn't name. Look at them, then keep or undo them first"
            )
        case Decision.CONFIRM:
            if run.status is not StepStatus.VERIFYING:
                raise RunError(f"step {run.step_id} isn't waiting to be checked")
            return run.with_status(StepStatus.DONE, now, note=None)
        case Decision.NOT_DONE:
            if run.status is not StepStatus.VERIFYING:
                raise RunError(f"step {run.step_id} isn't waiting to be checked")
            return run.with_status(
                StepStatus.FAILED, now, failures=run.failures + 1, note="you said it isn't done"
            )
        case Decision.RETRY:
            if run.status not in {StepStatus.FAILED, StepStatus.BLOCKED}:
                raise RunError(f"step {run.step_id} is {run.status.value}, so can't be retried")
            if not run.can_retry:
                raise RunError(
                    f"step {run.step_id} failed {MAX_STEP_FAILURES} times, so can only be "
                    "skipped, or the plan stopped"
                )
            return run.with_status(StepStatus.READY, now)
        case Decision.SKIP:
            if run.status not in {*_WAITING, StepStatus.FAILED, StepStatus.BLOCKED}:
                raise RunError(f"step {run.step_id} is {run.status.value}, so can't be skipped")
            return run.with_status(StepStatus.SKIPPED, now)
        case _:
            raise RunError("that can't be decided about one step")


def _prompt(plan: Plan, runs: list[StepRun], step: PlanStepDraft) -> str:
    """What the step's task is asked. Only the approved plan and Derrick's own records: never
    what an earlier step's model said, which could carry instructions from what it read."""
    criteria = {criterion.id: criterion.text for criterion in plan.draft.criteria}
    titles = {s.id: s.title for s in plan.draft.steps}
    lines = [
        f"Carry out one step of the plan I approved for: {plan.draft.goal}",
        "",
        f"Step {step.id}: {step.title}",
    ]
    if step.detail:
        lines.append(step.detail)
    if step.files:
        lines += ["", "Files it may change:"]
        lines += [f"- {impact.path} ({impact.change.value})" for impact in step.files]
    else:
        lines += ["", "It names no files, so it may change none."]
    lines += ["", "It must meet:"]
    lines += [f"- {criteria.get(c, c)}" for c in step.satisfies]
    if step.verification:
        lines += ["", "Check it with:"]
        lines += [f"- {check}" for check in step.verification]
    earlier = [run for run in runs if run.step_id != step.id and run.status in _FINISHED]
    if earlier:
        lines += ["", "Steps already finished:"]
        lines += [
            f"- {titles.get(run.step_id, run.step_id)}: {run.status.value}" for run in earlier
        ]
    lines += ["", "When it is finished, or you can't go on, call finish_step."]
    return "\n".join(lines)


def _step(plan: Plan, step_id: str) -> PlanStepDraft:
    for step in plan.draft.steps:
        if step.id == step_id:
            return step
    raise RunError(f"the plan has no step {step_id!r}")


def _real(workspace: Workspace, paths: Iterable[str]) -> set[str]:
    """The paths as they are in the project, as checkpoints record them."""
    found = set()
    for path in paths:
        try:
            found.add(workspace.check_writable(path).as_posix())
        except WorkspaceError:
            continue
    return found


def _short(text: str) -> str:
    return text if len(text) <= 500 else text[:499] + "…"
