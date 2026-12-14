"""Plans, in the database.

A plan is kept whole, as JSON, with the columns needed to find it. Nothing here deletes a plan:
a draft nobody approves becomes EXPIRED, and a replaced one SUPERSEDED. Every change is one
transaction, so a failure or cancellation leaves the plans as they were.
"""

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import Column, ColumnElement, String, Table, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from derrick_engine.contracts import InvalidPlanTransitionError, Plan, PlanStatus, utc_now
from derrick_engine.planning import is_expired
from derrick_engine.storage import Database, metadata

logger = logging.getLogger(__name__)

type Clock = Callable[[], datetime]

_plans = Table(
    "plans",
    metadata,
    Column("id", String, primary_key=True),
    Column("workspace", String, nullable=False, index=True),
    Column("session_id", String, nullable=False),
    Column("task_id", String, nullable=False, index=True),
    Column("status", String, nullable=False, index=True),
    Column("created_at", String, nullable=False),
    Column("document", String, nullable=False),
)

plans_table = _plans
"""For storing steps with their plans, in the same transactions."""

DECISIONS = frozenset({PlanStatus.APPROVED, PlanStatus.REJECTED})
"""What the user may decide about a draft. Deciding never grants a permission."""


class PlanError(Exception):
    """A plan can't be saved, found or changed. The message is safe to show."""


class PlanStore:
    def __init__(self, database: Database, clock: Clock = utc_now) -> None:
        self._engine = database.engine
        self._clock = clock

    async def save(self, plan: Plan) -> Plan:
        """Keep a new draft, replacing any earlier draft from the same session.

        A session is one planning conversation, so revising a plan replaces its draft, which is
        kept as SUPERSEDED. Returns the plan as kept, numbered after the one it replaces. If saving
        fails, nothing changes, and the earlier draft is still a draft.
        """
        if plan.status is not PlanStatus.DRAFT:
            raise PlanError("only a draft can be saved as a new plan")
        now = self._clock()
        try:
            async with self._engine.begin() as connection:
                await self._expire(connection, now)
                earlier = [
                    old
                    for old in await self._load(
                        connection,
                        (_plans.c.session_id == plan.session_id)
                        & (_plans.c.status == PlanStatus.DRAFT),
                    )
                    if old.workspace == plan.workspace
                ]
                if earlier:
                    latest = max(earlier, key=lambda old: old.version)
                    plan = plan.model_copy(
                        update={"version": latest.version + 1, "supersedes": latest.id}
                    )
                    for old in earlier:
                        await self._replace(
                            connection, old, old.with_status(PlanStatus.SUPERSEDED, now)
                        )
                await connection.execute(insert(_plans).values(_row(plan)))
        except SQLAlchemyError as exc:
            raise PlanError(f"the plan couldn't be saved: {type(exc).__name__}") from None
        return plan

    async def get(self, plan_id: str) -> Plan:
        """A plan, with drafts that are too old marked EXPIRED first."""
        found = await self._read(_plans.c.id == plan_id)
        if not found:
            raise PlanError("there is no such plan, or it is damaged")
        return found[0]

    async def find(self, id_start: str) -> Plan:
        """A plan by its ID, or enough of the start of it to match only that plan."""
        if not id_start:
            raise PlanError("say which plan")
        try:
            async with self._engine.connect() as connection:
                ids = (
                    await connection.execute(
                        select(_plans.c.id)
                        .where(_plans.c.id.startswith(id_start, autoescape=True))
                        .limit(2)
                    )
                ).all()
        except SQLAlchemyError as exc:
            raise PlanError(f"plans can't be read: {type(exc).__name__}") from None
        if len(ids) > 1:
            raise PlanError(f"more than one plan starts with {id_start!r}. Give more of its ID")
        if not ids:
            raise PlanError(f"there is no plan {id_start!r}")
        return await self.get(ids[0].id)

    async def for_workspace(self, workspace: Path) -> Sequence[Plan]:
        """A workspace's plans, newest first."""
        return await self._read(_plans.c.workspace == _key(workspace))

    async def latest_for_task(self, task_id: str) -> Plan | None:
        """The newest plan a task saved, if it saved one."""
        found = await self._read(_plans.c.task_id == task_id)
        return found[0] if found else None

    async def decide(self, plan_id: str, status: PlanStatus) -> Plan:
        """Approve or reject a draft, for the user. Never offered to a model.

        Refused if the draft has expired, was replaced, or has questions that block approval.
        Approving a plan allows nothing: each change still needs permission when it is made.
        """
        if status not in DECISIONS:
            raise PlanError("a plan can only be approved or rejected")
        now = self._clock()
        try:
            async with self._engine.begin() as connection:
                await self._expire(connection, now)
                found = await self._load(connection, _plans.c.id == plan_id)
                if not found:
                    raise PlanError("there is no such plan, or it is damaged")
                (plan,) = found
                try:
                    decided = plan.with_status(status, now)
                except InvalidPlanTransitionError as exc:
                    raise PlanError(f"the plan is {plan.status.value}, so {exc}") from None
                await self._replace(connection, plan, decided)
        except SQLAlchemyError as exc:
            raise PlanError(f"the decision couldn't be saved: {type(exc).__name__}") from None
        return decided

    async def _read(self, condition: ColumnElement[bool]) -> list[Plan]:
        try:
            async with self._engine.begin() as connection:
                await self._expire(connection, self._clock())
                return await self._load(connection, condition)
        except SQLAlchemyError as exc:
            raise PlanError(f"plans can't be read: {type(exc).__name__}") from None

    async def _load(
        self, connection: AsyncConnection, condition: ColumnElement[bool]
    ) -> list[Plan]:
        query = (
            select(_plans.c.id, _plans.c.document)
            .where(condition)
            .order_by(_plans.c.created_at.desc(), _plans.c.id)
        )
        plans = []
        for row in (await connection.execute(query)).all():
            try:
                plans.append(Plan.model_validate_json(row.document))
            except ValidationError:
                # Kept, as it may be the only copy, but never used.
                logger.warning("Plan %s is damaged, so was left out", row.id)
        return plans

    async def _expire(self, connection: AsyncConnection, now: datetime) -> None:
        """Mark drafts nobody approved in time as EXPIRED. They are kept."""
        for plan in await self._load(connection, _plans.c.status == PlanStatus.DRAFT):
            if is_expired(plan, now):
                await self._replace(connection, plan, plan.with_status(PlanStatus.EXPIRED, now))

    @staticmethod
    async def _replace(connection: AsyncConnection, old: Plan, new: Plan) -> None:
        """Change a plan, unless another process changed it first."""
        result = await connection.execute(
            update(_plans)
            .where((_plans.c.id == old.id) & (_plans.c.status == old.status))
            .values(status=new.status, document=new.model_dump_json())
        )
        if result.rowcount != 1:
            raise PlanError("the plan was changed by something else meanwhile. Try again")


def _row(plan: Plan) -> dict[str, str]:
    return {
        "id": plan.id,
        "workspace": _key(plan.workspace),
        "session_id": plan.session_id,
        "task_id": plan.task_id,
        "status": plan.status,
        "created_at": plan.created_at.astimezone(UTC).isoformat(),  # so that it sorts
        "document": plan.model_dump_json(),
    }


def _key(workspace: Path) -> str:
    return str(workspace.resolve())
