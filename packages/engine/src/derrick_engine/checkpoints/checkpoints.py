"""Making checkpoints, and finding what has changed since."""

import asyncio
import fcntl
import hashlib
import itertools
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from derrick_engine.checkpoints.contents import Contents, identify
from derrick_engine.checkpoints.readers import Identify, Known, Measure, Save
from derrick_engine.checkpoints.records import (
    KEPT_PER_WORKSPACE,
    Change,
    ChangeStatus,
    Checkpoint,
    CheckpointError,
    CheckpointStatus,
    Records,
)
from derrick_engine.checkpoints.undoing import Combined
from derrick_engine.config import CheckpointSettings
from derrick_engine.contracts import Contract
from derrick_engine.sandbox import Entry, Identity, Tree, Workspace, WorkspaceError, find_hidden
from derrick_engine.storage import Database, data_dir

logger = logging.getLogger(__name__)

_SPARE_BYTES = 1_000_000_000
_ABANDONED_SECONDS = 24 * 60 * 60


class _Snapshot(Contract):
    """A whole workspace, while a command runs in it."""

    files: dict[str, Entry]
    hidden: frozenset[Identity]


_KNOWN: TypeAdapter[Known] = TypeAdapter(Known)

type Keep = Callable[[], Awaitable[Collection[str] | None]]
"""The sessions whose checkpoints must not expire yet, or None if that can't be told now."""


class Checkpoints:
    """Before an operation, call `begin`. Afterwards, call `finish`. Hold `lock` throughout.

    If a path's name is known, only it is saved. Otherwise the whole workspace is, because
    nothing can tell what a command will do.
    """

    def __init__(
        self,
        database: Database,
        limits: CheckpointSettings,
        directory: Path | None = None,
        *,
        share_sensitive: bool = False,
        keep: Keep | None = None,
    ) -> None:
        """`share_sensitive` must match the sandbox's, or secrets could be copied needlessly.

        `keep` names sessions whose checkpoints are kept beyond the usual number, such as the
        steps of a plan still being carried out, which may yet be undone as a whole.
        """
        self._hide_sensitive = not share_sensitive
        self._keep = keep
        self._records = Records(database)
        self._limits = limits
        self._directory = directory or data_dir() / "checkpoints"
        self.contents = Contents(self._directory / "contents")
        self._known: dict[Path, Known] = {}
        self._locks: dict[Path, asyncio.Lock] = {}
        self._tidied = False

    @asynccontextmanager
    async def lock(self, workspace: Workspace) -> AsyncIterator[None]:
        """Otherwise one operation's changes could be taken for another's.

        Also keeps out other Derrick processes, which have their own `Checkpoints`. It waits for
        them, and stops waiting if cancelled. Raises `CheckpointError`.
        """
        async with self._locks.setdefault(workspace.root, asyncio.Lock()):
            name = hashlib.sha256(os.fsencode(workspace.root)).hexdigest()
            try:
                descriptor = await asyncio.to_thread(_open_lock, self._directory / "locks" / name)
            except OSError as exc:
                raise CheckpointError(
                    f"the project couldn't be locked: {exc.strerror or type(exc).__name__}"
                ) from None
            try:
                while True:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.05)
                yield
            finally:
                os.close(descriptor)  # which unlocks it

    async def problem(self, workspace: Workspace, paths: Sequence[str] | None) -> str | None:
        """Why an operation couldn't be undone, if so."""
        try:
            await asyncio.to_thread(self._measure, workspace, paths)
        except (CheckpointError, WorkspaceError) as exc:
            return str(exc)
        except OSError as exc:
            return exc.strerror or type(exc).__name__
        return None

    async def begin(
        self, checkpoint: Checkpoint, workspace: Workspace, paths: Sequence[str] | None
    ) -> Checkpoint:
        """Save what could change. Raises `CheckpointError` if it can't all be saved.

        Also raises `WorkspaceError` if a path may not be changed.
        """
        await self._tidy()
        try:
            changes: Sequence[Change] = ()
            if paths is None:
                await asyncio.to_thread(self._save_all, checkpoint, workspace)
            else:
                changes = await asyncio.to_thread(self._save, workspace, paths)
            await self._records.add(checkpoint, changes)
            await self._expire(checkpoint.workspace)
        except OSError as exc:
            raise CheckpointError(exc.strerror or type(exc).__name__) from exc
        except SQLAlchemyError as exc:
            raise CheckpointError(f"the database failed: {type(exc).__name__}") from exc
        return checkpoint

    async def finish(
        self, checkpoint: Checkpoint, workspace: Workspace, *, interrupted: bool = False
    ) -> None:
        """Record what changed. Never fails, but the checkpoint may be left open."""
        if interrupted and not checkpoint.whole:
            return  # it may still be writing the file
        try:
            if checkpoint.whole:
                changes = await asyncio.to_thread(self._compare_all, checkpoint, workspace, True)
            else:
                saved = await self._records.changes(checkpoint)
                changes = await asyncio.to_thread(self._compare, workspace, saved)
            changed = any(change.before != change.after for change in changes)
            status = CheckpointStatus.UNDOABLE if changed else CheckpointStatus.UNCHANGED
            await self._records.update(checkpoint, status, changes if changed else ())
        except Exception:
            # The user is told when they undo it.
            logger.exception("Could not find what an operation changed")
        else:
            self._snapshot_path(checkpoint).unlink(missing_ok=True)

    async def undoable(self, workspace: Workspace) -> list[Checkpoint]:
        """A workspace's checkpoints that could be undone, newest first."""
        return await self._records.undoable(workspace.root)

    async def changes(self, checkpoint: Checkpoint, workspace: Workspace) -> list[Change]:
        """What an operation changed. If that isn't known, everything that has changed since."""
        if checkpoint.status is CheckpointStatus.OPEN and checkpoint.whole:
            return await asyncio.to_thread(self._compare_all, checkpoint, workspace, False)
        return await self._records.changes(checkpoint)

    async def changed_in(self, session_id: str, workspace: Workspace) -> tuple[list[str], bool]:
        """Every path that operations in a session changed, and whether that is all of them.

        Where an operation was interrupted before what it changed was recorded, every path it
        could have changed is included. If a checkpoint has expired, what it changed is no
        longer known. Files hidden from commands, such as those that may hold secrets, aren't
        saved, so changes to them aren't seen.
        """
        changed: set[str] = set()
        complete = True
        for checkpoint in await self._records.for_session(session_id):
            match checkpoint.status:
                case CheckpointStatus.UNCHANGED:
                    continue
                case CheckpointStatus.EXPIRED:
                    complete = False
                case CheckpointStatus.OPEN if not checkpoint.whole:
                    changed.update(c.path for c in await self._records.changes(checkpoint))
                case _:
                    changed.update(
                        change.path
                        for change in await self.changes(checkpoint, workspace)
                        if change.before != change.after
                        and change.status is not ChangeStatus.RESTORED
                    )
        return sorted(changed), complete

    async def combine(
        self,
        sessions: Sequence[str],
        workspace: Workspace,
        only: Collection[str] | None = None,
    ) -> tuple[list[Combined], set[str]]:
        """What operations in the sessions changed that hasn't been undone, one change per path.

        `sessions` are taken in order, each oldest first. Also returns every path any of them is
        known to have changed, undone or not. Raises `CheckpointError` if any has expired, or
        what one saved is missing: then what they changed can't all be put back.
        """
        found: dict[str, list[tuple[Checkpoint, Change]]] = {}
        known: set[str] = set()
        for session in sessions:
            for checkpoint in await self._records.for_session(session):
                if checkpoint.status is CheckpointStatus.EXPIRED:
                    raise CheckpointError(
                        "some of what it changed is no longer saved, because its checkpoints "
                        "expired, so none of it can be undone"
                    )
                if checkpoint.status is CheckpointStatus.UNCHANGED:
                    continue
                recorded = await self._records.changes(checkpoint)
                known.update(change.path for change in recorded)
                if checkpoint.status is CheckpointStatus.UNDONE:
                    continue
                changes = await self.changes(checkpoint, workspace)
                known.update(change.path for change in changes)
                settled = {c.path for c in recorded if c.status is not ChangeStatus.PENDING}
                for change in changes:
                    if change.path in settled or change.status is not ChangeStatus.PENDING:
                        continue
                    if only is not None and change.path not in only:
                        continue
                    found.setdefault(change.path, []).append((checkpoint, change))
        return [_combine(path, sources) for path, sources in sorted(found.items())], known

    async def update(
        self, checkpoint: Checkpoint, status: CheckpointStatus, changes: Sequence[Change]
    ) -> None:
        """Record what has been undone."""
        await self._records.update(checkpoint, status, changes)
        if status is CheckpointStatus.UNDONE:
            self._snapshot_path(checkpoint).unlink(missing_ok=True)

    # These block.

    def _measure(self, workspace: Workspace, paths: Sequence[str] | None) -> None:
        measure = Measure(self._limits)
        tree = Tree(workspace)
        if paths is None:
            tree.scan(
                measure, hidden=find_hidden(workspace, sensitive=self._hide_sensitive), strict=True
            )
        else:
            for path in paths:
                try:
                    real = workspace.check_writable(path)
                except WorkspaceError:
                    continue  # so the tool will refuse to change it
                tree.state(real.as_posix(), measure, strict=True)
        if self.contents.free_space() < measure.bytes + _SPARE_BYTES:
            raise CheckpointError("there isn't enough disk space")

    def _save(self, workspace: Workspace, paths: Sequence[str]) -> list[Change]:
        read = Save(self._limits, {}, self.contents)
        tree = Tree(workspace)
        found: dict[str, Entry | None] = {}
        for path in paths:
            real = workspace.check_writable(path)
            for directory in reversed(real.parents[:-1]):
                if tree.state(directory.as_posix(), read, strict=True) is None:
                    found[directory.as_posix()] = None  # so it will be created
            found[real.as_posix()] = tree.state(real.as_posix(), read, strict=True)
        return [Change(path=path, before=entry, after=None) for path, entry in found.items()]

    def _save_all(self, checkpoint: Checkpoint, workspace: Workspace) -> None:
        root = workspace.root
        read = Save(self._limits, self._load_known(root), self.contents)
        hidden = find_hidden(workspace, sensitive=self._hide_sensitive)
        files = Tree(workspace).scan(read, hidden=hidden, strict=True)
        snapshot = _Snapshot(files=files, hidden=hidden)
        _write(self._snapshot_path(checkpoint), snapshot.model_dump_json())
        self._known[root] = read.known
        _write(self._known_path(root), json.dumps(read.known))

    def _compare(self, workspace: Workspace, saved: Sequence[Change]) -> list[Change]:
        tree = Tree(workspace)
        return [
            change.model_copy(update={"after": tree.state(change.path, identify_file)})
            for change in saved
        ]

    def _compare_all(
        self, checkpoint: Checkpoint, workspace: Workspace, limited: bool
    ) -> list[Change]:
        try:
            text = self._snapshot_path(checkpoint).read_text()
            snapshot = _Snapshot.model_validate_json(text)
        except (OSError, ValidationError):
            raise CheckpointError("the saved list of files is missing or damaged") from None
        read = Identify(self._limits if limited else None, self._load_known(workspace.root))
        hidden = snapshot.hidden | find_hidden(workspace, sensitive=self._hide_sensitive)
        before, after = snapshot.files, Tree(workspace).scan(read, hidden=hidden, strict=False)
        self._known[workspace.root] = read.known
        return [
            Change(path=path, before=before.get(path), after=after.get(path))
            for path in sorted(before.keys() | after.keys())
            if before.get(path) != after.get(path)
        ]

    def _load_known(self, root: Path) -> Known:
        if root not in self._known:
            self._known[root] = {}
            with suppress(OSError, ValidationError):
                text = self._known_path(root).read_text()
                self._known[root] = _KNOWN.validate_json(text)
        return self._known[root]

    def _known_path(self, root: Path) -> Path:
        name = hashlib.sha256(os.fsencode(root)).hexdigest()
        return self._directory / "known" / f"{name}.json"

    def _snapshot_path(self, checkpoint: Checkpoint) -> Path:
        return self._directory / "snapshots" / f"{checkpoint.id}.json"

    # Removing old ones.

    async def _expire(self, workspace: Path) -> None:
        """Forget all but the newest that can be undone, except those that must be kept."""
        kept: Collection[str] = ()
        if self._keep is not None:
            try:
                found = await self._keep()
            except Exception:  # keeping too much is safe; losing one isn't
                logger.warning("checkpoints weren't expired: those to keep couldn't be found")
                return
            if found is None:
                return
            kept = found
        old = [
            checkpoint
            for checkpoint in await self._records.undoable(workspace)
            if checkpoint.session_id not in kept
        ][KEPT_PER_WORKSPACE:]
        await self._records.expire(old)
        for checkpoint in old:
            self._snapshot_path(checkpoint).unlink(missing_ok=True)

    async def _tidy(self) -> None:
        """Remove contents that nothing needs, once each time Derrick runs."""
        if self._tidied:
            return
        self._tidied = True
        try:
            used = await self._records.contents_needed()
            needed = {checkpoint.id for checkpoint in await self._records.undoable()}
            await asyncio.to_thread(self._remove_unused, used, needed)
        except (OSError, SQLAlchemyError, ValidationError):
            logger.exception("Could not remove old checkpoints")

    def _remove_unused(self, used: set[str], checkpoints: set[str]) -> None:
        # Those of commands that never finished. If one can't be read, nothing is removed.
        for path in (self._directory / "snapshots").glob("*.json"):
            # A new one may belong to another process that is about to record its checkpoint.
            age = time.time() - path.stat().st_mtime
            if path.stem not in checkpoints and age > _ABANDONED_SECONDS:
                path.unlink()
                continue
            snapshot = _Snapshot.model_validate_json(path.read_text())
            used.update(entry.content for entry in snapshot.files.values())
        self.contents.remove_unused(used)


def _combine(path: str, sources: list[tuple[Checkpoint, Change]]) -> Combined:
    def unknown(checkpoint: Checkpoint) -> bool:
        return checkpoint.status is CheckpointStatus.OPEN

    gap = any(
        not unknown(earlier) and later.before != change.after
        for (earlier, change), (_, later) in itertools.pairwise(sources)
    )
    return Combined(
        path=path,
        before=sources[0][1].before,
        after=sources[-1][1].after,
        interrupted=any(unknown(checkpoint) for checkpoint, _ in sources),
        gap=gap,
        sources=tuple(sources),
    )


def identify_file(path: str, info: os.stat_result, file: BinaryIO) -> str:
    """For `Tree.state`."""
    return identify(file)


def _write(path: Path, text: str) -> None:
    """Replace a file that only the user can read."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f"{uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(text)
        temporary.rename(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _open_lock(path: Path) -> int:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
