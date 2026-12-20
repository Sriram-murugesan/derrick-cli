"""How carrying out each step of a plan is going, in the database.

Starting a plan and creating its steps is one transaction, and so is every change. A change is
refused if something else changed the same step first, so two processes can't both run a step.
Every attempt at a step is recorded with the session it ran in, so that everything a step changed
can be found again, whichever attempt changed it. Nothing here deletes a step or an attempt.
"""

from collections.abc import Callable, Sequence
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import Column, Integer, String, Table, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from derrick_engine.contracts import (
    InvalidPlanTransitionError,
    Plan,
    PlanStatus,
    StepAttempt,
    StepReport,
    StepRun,
    StepStatus,
    utc_now,
)
from derrick_engine.plans.store import PlanError, PlanStore, plans_table
from derrick_engine.sandbox import remove_secrets
from derrick_engine.storage import Database, metadata

type Clock = Callable[[], datetime]

_steps = Table(
    "plan_steps",
    metadata,
    Column("plan_id", String, primary_key=True),
    Column("step_id", String, primary_key=True),
    Column("position", Integer, nullable=False),
    Column("status", String, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("session_id", String, index=True),
    Column("document", String, nullable=False),
)

_attempts = Table(
    "plan_attempts",
    metadata,
    Column("session_id", String, primary_key=True),
    Column("plan_id", String, nullable=False, index=True),
    Column("step_id", String, nullable=False),
    Column("number", Integer, nullable=False),
    Column("started_at", String, nullable=False),
)

FINISHED = frozenset({PlanStatus.COMPLETED, PlanStatus.CANCELLED})
"""How the user may end carrying out a plan."""


class StepStore:
    def __init__(self, database: Database, clock: Clock = utc_now) -> None:
        self._engine = database.engine
        self._clock = clock

    async def start(self, plan_id: str) -> tuple[Plan, list[StepRun]]:
        """Begin carrying out an approved plan, or carry on with one already begun.

        Returns the plan and its steps, in order. Refused for a plan in any other state.
        """
        now = self._clock()
        try:
            async with self._engine.begin() as connection:
                plan = await _plan(connection, plan_id)
                if plan.status is PlanStatus.APPROVED:
                    started = plan.with_status(PlanStatus.IN_PROGRESS, now)
                    await PlanStore._replace(connection, plan, started)
                    runs = [
                        StepRun(plan_id=plan.id, step_id=step, position=index, updated_at=now)
                        for index, step in enumerate(plan.order)
                    ]
                    await connection.execute(insert(_steps), [_row(run) for run in runs])
                    return started, runs
                if plan.status is not PlanStatus.IN_PROGRESS:
                    raise PlanError(f"the plan is {plan.status.value}, so it can't be carried out")
                return plan, await _load(connection, plan.id)
        except SQLAlchemyError as exc:
            raise PlanError(f"the plan couldn't be started: {type(exc).__name__}") from None

    async def steps(self, plan_id: str) -> list[StepRun]:
        """A plan's steps, in order. Empty if it hasn't been started."""
        try:
            async with self._engine.connect() as connection:
                return await _load(connection, plan_id)
        except SQLAlchemyError as exc:
            raise PlanError(f"the steps can't be read: {type(exc).__name__}") from None

    async def change(self, old: StepRun, new: StepRun) -> StepRun:
        """Save a changed step, unless something else changed it since `old` was read."""
        try:
            async with self._engine.begin() as connection:
                await _replace(connection, old, new)
        except SQLAlchemyError as exc:
            raise PlanError(f"the step couldn't be saved: {type(exc).__name__}") from None
        return new

    async def begin_attempt(self, old: StepRun, new: StepRun) -> StepRun:
        """Save a step that has started running, and record the attempt, all at once."""
        if new.status is not StepStatus.RUNNING or new.session_id is None:
            raise ValueError("an attempt starts a step running, in a session of its own")
        attempt = StepAttempt(
            plan_id=new.plan_id,
            step_id=new.step_id,
            session_id=new.session_id,
            number=new.attempts,
            started_at=new.updated_at,
        )
        try:
            async with self._engine.begin() as connection:
                await _replace(connection, old, new)
                await connection.execute(
                    insert(_attempts).values(
                        **attempt.model_dump(exclude={"started_at"}),
                        started_at=attempt.started_at.isoformat(),
                    )
                )
        except SQLAlchemyError as exc:
            raise PlanError(f"the step couldn't be started: {type(exc).__name__}") from None
        return new

    async def attempts(self, plan_id: str, step_id: str) -> list[StepAttempt]:
        """Every attempt at a step, oldest first."""
        query = (
            select(_attempts)
            .where((_attempts.c.plan_id == plan_id) & (_attempts.c.step_id == step_id))
            .order_by(_attempts.c.number)
        )
        try:
            async with self._engine.connect() as connection:
                rows = (await connection.execute(query)).mappings().all()
            return [StepAttempt.model_validate(dict(row)) for row in rows]
        except SQLAlchemyError as exc:
            raise PlanError(f"the attempts can't be read: {type(exc).__name__}") from None
        except ValidationError:
            raise PlanError("an attempt at this step is damaged") from None

    async def sessions_in_progress(self) -> set[str]:
        """The session of every attempt at a step of a plan still being carried out.

        What they changed may still be undone with their step, so must be kept until it ends.
        """
        query = (
            select(_attempts.c.session_id)
            .join(plans_table, plans_table.c.id == _attempts.c.plan_id)
            .where(plans_table.c.status == PlanStatus.IN_PROGRESS.value)
        )
        try:
            async with self._engine.connect() as connection:
                return set((await connection.execute(query)).scalars().all())
        except SQLAlchemyError as exc:
            raise PlanError(f"the attempts can't be read: {type(exc).__name__}") from None

    async def attempt_in(self, session_id: str) -> tuple[Plan, StepAttempt] | None:
        """The plan and attempt that ran in a session, if one did."""
        query = select(_attempts).where(_attempts.c.session_id == session_id)
        try:
            async with self._engine.connect() as connection:
                row = (await connection.execute(query)).mappings().first()
                if row is None:
                    return None
                attempt = StepAttempt.model_validate(dict(row))
                return await _plan(connection, attempt.plan_id), attempt
        except SQLAlchemyError as exc:
            raise PlanError(f"the attempts can't be read: {type(exc).__name__}") from None
        except ValidationError:
            raise PlanError("an attempt at a step is damaged") from None

    async def report(
        self, plan_id: str, step_id: str, session_id: str, report: StepReport
    ) -> StepRun:
        """Keep what the model said about the attempt running in `session_id`.

        Only the attempt now running may report, and only once. It decides nothing.
        """
        report = report.model_copy(update={"summary": remove_secrets(report.summary)})
        try:
            async with self._engine.begin() as connection:
                found = [run for run in await _load(connection, plan_id) if run.step_id == step_id]
                if not found:
                    raise PlanError("that step isn't being carried out")
                (run,) = found
                if run.status is not StepStatus.RUNNING or run.session_id != session_id:
                    raise PlanError("that step isn't being carried out by this task")
                if run.report is not None:
                    raise PlanError("this attempt has already reported")
                changed = run.with_status(run.status, self._clock(), report=report)
                await _replace(connection, run, changed)
        except SQLAlchemyError as exc:
            raise PlanError(f"the report couldn't be saved: {type(exc).__name__}") from None
        return changed

    async def finish(self, plan_id: str, status: PlanStatus, steps: Sequence[StepRun] = ()) -> Plan:
        """End carrying out a plan, changing `steps` with it, all at once."""
        if status not in FINISHED:
            raise PlanError("carrying out a plan can only be completed or stopped")
        now = self._clock()
        try:
            async with self._engine.begin() as connection:
                plan = await _plan(connection, plan_id)
                if plan.status is not PlanStatus.IN_PROGRESS:
                    raise PlanError(f"the plan is {plan.status.value}, not being carried out")
                current = {run.step_id: run for run in await _load(connection, plan_id)}
                for new in steps:
                    await _replace(connection, current[new.step_id], new)
                try:
                    ended = plan.with_status(status, now)
                except InvalidPlanTransitionError as exc:
                    raise PlanError(str(exc)) from None
                await PlanStore._replace(connection, plan, ended)
        except SQLAlchemyError as exc:
            raise PlanError(f"the plan couldn't be saved: {type(exc).__name__}") from None
        return ended


async def _plan(connection: AsyncConnection, plan_id: str) -> Plan:
    row = (
        await connection.execute(select(plans_table.c.document).where(plans_table.c.id == plan_id))
    ).first()
    if row is None:
        raise PlanError("there is no such plan, or it is damaged")
    try:
        return Plan.model_validate_json(row.document)
    except ValidationError:
        raise PlanError("there is no such plan, or it is damaged") from None


async def _load(connection: AsyncConnection, plan_id: str) -> list[StepRun]:
    query = select(_steps.c.document).where(_steps.c.plan_id == plan_id).order_by(_steps.c.position)
    runs = []
    for row in (await connection.execute(query)).all():
        try:
            runs.append(StepRun.model_validate_json(row.document))
        except ValidationError:
            # A step that can't be read can't be carried out safely, so neither can the plan.
            raise PlanError("a step of this plan is damaged, so it can't be carried out") from None
    return runs


async def _replace(connection: AsyncConnection, old: StepRun, new: StepRun) -> None:
    if (old.plan_id, old.step_id) != (new.plan_id, new.step_id):
        raise ValueError("a step can only be replaced by itself")
    result = await connection.execute(
        update(_steps)
        .where(
            (_steps.c.plan_id == old.plan_id)
            & (_steps.c.step_id == old.step_id)
            & (_steps.c.revision == old.revision)
        )
        .values(_row(new))
    )
    if result.rowcount != 1:
        raise PlanError("the step was changed by something else meanwhile. Try again")


def _row(run: StepRun) -> dict[str, object]:
    return {
        "plan_id": run.plan_id,
        "step_id": run.step_id,
        "position": run.position,
        "status": run.status.value,
        "revision": run.revision,
        "session_id": run.session_id,
        "document": run.model_dump_json(),
    }
