"""Checkpoints in the database. File contents are kept elsewhere."""

import json
from collections.abc import Collection, Sequence
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, Field
from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    String,
    Table,
    bindparam,
    delete,
    insert,
    select,
    update,
)

from derrick_engine.contracts import Contract, new_id, utc_now
from derrick_engine.sandbox import Entry
from derrick_engine.storage import Database, metadata

KEPT_PER_WORKSPACE = 50

_checkpoints = Table(
    "checkpoints",
    metadata,
    Column("number", Integer, primary_key=True),  # the order they were made in
    Column("id", String, nullable=False, unique=True),
    Column("operation_id", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("session_id", String, nullable=False),
    Column("workspace", String, nullable=False, index=True),
    Column("tool", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("whole", Boolean, nullable=False),
    Column("created_at", String, nullable=False),
    Column("status", String, nullable=False),
)
_files = Table(
    "checkpoint_files",
    metadata,
    Column("checkpoint_id", String, primary_key=True),
    Column("path", String, primary_key=True),
    Column("existed", Boolean, nullable=False),
    Column("before", String),
    Column("after", String),
    Column("status", String, nullable=False),
)


class CheckpointError(Exception):
    """Files can't be saved. The message is safe to show."""


class CheckpointStatus(StrEnum):
    OPEN = "open"
    """The operation hasn't finished, or Derrick was stopped, so what it changed isn't known."""
    UNDOABLE = "undoable"
    UNCHANGED = "unchanged"
    UNDONE = "undone"
    EXPIRED = "expired"


class ChangeStatus(StrEnum):
    PENDING = "pending"
    RESTORED = "restored"
    KEPT = "kept"
    """The user chose to leave it as it was."""


class Checkpoint(Contract):
    """Made before an operation that could change files."""

    id: str = Field(default_factory=new_id)
    operation_id: str
    """Of the operation's entry in the audit log."""
    task_id: str
    session_id: str
    workspace: Path
    tool: str
    subject: str
    whole: bool
    """Whether it is of the whole workspace."""
    created_at: AwareDatetime = Field(default_factory=utc_now)
    status: CheckpointStatus = CheckpointStatus.OPEN


class Change(Contract):
    """What an operation did to a path."""

    path: str
    before: Entry | None
    after: Entry | None
    status: ChangeStatus = ChangeStatus.PENDING


class Records:
    def __init__(self, database: Database) -> None:
        self._engine = database.engine

    async def add(self, checkpoint: Checkpoint, changes: Sequence[Change]) -> None:
        values = checkpoint.model_dump(mode="json")
        async with self._engine.begin() as connection:
            await connection.execute(insert(_checkpoints).values(values))
            if changes:
                await connection.execute(
                    insert(_files), [_row(checkpoint, change) for change in changes]
                )

    async def update(
        self, checkpoint: Checkpoint, status: CheckpointStatus, changes: Sequence[Change] = ()
    ) -> None:
        """Change a checkpoint's status, and some of its files."""
        mine = _files.c.checkpoint_id == checkpoint.id
        async with self._engine.begin() as connection:
            if changes:
                await connection.execute(
                    delete(_files).where(mine, _files.c.path == bindparam("p")),
                    [{"p": change.path} for change in changes],
                )
                await connection.execute(
                    insert(_files), [_row(checkpoint, change) for change in changes]
                )
            if status is CheckpointStatus.UNCHANGED:
                await connection.execute(delete(_files).where(mine))
            await connection.execute(
                update(_checkpoints)
                .where(_checkpoints.c.id == checkpoint.id)
                .values(status=status.value)
            )

    async def undoable(self, workspace: Path | None = None) -> list[Checkpoint]:
        """Those that could be undone, newest first."""
        query = (
            select(_checkpoints)
            .where(_checkpoints.c.status.in_(["open", "undoable"]))
            .order_by(_checkpoints.c.number.desc())
        )
        if workspace is not None:
            query = query.where(_checkpoints.c.workspace == str(workspace))
        async with self._engine.connect() as connection:
            rows = (await connection.execute(query)).mappings().all()
        return [_checkpoint(dict(row)) for row in rows]

    async def for_session(self, session_id: str) -> list[Checkpoint]:
        """A session's checkpoints, oldest first."""
        query = (
            select(_checkpoints)
            .where(_checkpoints.c.session_id == session_id)
            .order_by(_checkpoints.c.number)
        )
        async with self._engine.connect() as connection:
            rows = (await connection.execute(query)).mappings().all()
        return [_checkpoint(dict(row)) for row in rows]

    async def changes(self, checkpoint: Checkpoint) -> list[Change]:
        query = (
            select(_files).where(_files.c.checkpoint_id == checkpoint.id).order_by(_files.c.path)
        )
        async with self._engine.connect() as connection:
            rows = (await connection.execute(query)).all()
        return [
            Change(
                path=row.path,
                before=Entry.model_validate_json(row.before) if row.before else None,
                after=Entry.model_validate_json(row.after) if row.after else None,
                status=ChangeStatus(row.status),
            )
            for row in rows
        ]

    async def expire(self, checkpoints: Collection[Checkpoint]) -> None:
        """Forget what they saved."""
        async with self._engine.begin() as connection:
            for checkpoint in checkpoints:
                await connection.execute(
                    delete(_files).where(_files.c.checkpoint_id == checkpoint.id)
                )
                await connection.execute(
                    update(_checkpoints)
                    .where(_checkpoints.c.id == checkpoint.id)
                    .values(status=CheckpointStatus.EXPIRED.value)
                )

    async def contents_needed(self) -> set[str]:
        """The IDs of contents that could be restored."""
        query = (
            select(_files.c.before)
            .join(_checkpoints, _checkpoints.c.id == _files.c.checkpoint_id)
            .where(_checkpoints.c.status.in_(["open", "undoable"]))
            .where(_files.c.before.is_not(None))
        )
        async with self._engine.connect() as connection:
            rows = (await connection.execute(query)).scalars().all()
        return {json.loads(row)["content"] for row in rows}


def _row(checkpoint: Checkpoint, change: Change) -> dict[str, Any]:
    return {
        "checkpoint_id": checkpoint.id,
        "path": change.path,
        "existed": change.before is not None,
        "before": change.before.model_dump_json() if change.before else None,
        "after": change.after.model_dump_json() if change.after else None,
        "status": change.status.value,
    }


def _checkpoint(row: dict[str, Any]) -> Checkpoint:
    del row["number"]
    row["created_at"] = datetime.fromisoformat(row["created_at"])
    return Checkpoint.model_validate(row)
