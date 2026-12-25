"""Putting files back as they were before an operation."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from pathlib import Path
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from derrick_engine.checkpoints import (
    Change,
    ChangeStatus,
    Checkpoint,
    CheckpointError,
    Checkpoints,
    CheckpointStatus,
    Combined,
    DamagedError,
    StepUndoPlan,
    UndoAction,
    UndoError,
    UndoFile,
    UndoPlan,
    UndoResult,
    identify_file,
)
from derrick_engine.config import PermissionRule
from derrick_engine.contracts import (
    ExecutionResult,
    ExecutionStatus,
    Permission,
    TaskOrigin,
)
from derrick_engine.permissions import DecidedBy, PermissionManager
from derrick_engine.sandbox import Entry, Tree, Workspace, WorkspaceError
from derrick_engine.storage import AuditDecision, AuditEntry, AuditLog

logger = logging.getLogger(__name__)

_MAX_AUDITED = 50
_CHANGED = "it has changed since"
_INTERRUPTED = "an operation that changed it was interrupted, so it may hold others' changes"
_CACHES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
"""Directories that tools fill by themselves, such as when running the tests."""

type Guard = Callable[[str], Awaitable[str | None]]
"""Why the changes made in a session may not be undone one at a time, if so."""


class Undo:
    """Only the user may undo. It isn't a tool, so a model can't ask for it."""

    def __init__(
        self,
        *,
        checkpoints: Checkpoints,
        permissions: PermissionManager,
        audit: AuditLog,
        origin: TaskOrigin,
        guard: Guard | None = None,
    ) -> None:
        """`guard` keeps changes that must be undone together, such as a plan's step, whole."""
        self._checkpoints = checkpoints
        self._permissions = permissions
        self._audit = audit
        self._origin = origin
        self._guard = guard

    async def preview(self, directory: Path) -> UndoPlan | None:
        """The latest operation in a workspace that can be undone. Changes nothing.

        Raises `UndoError`.
        """
        try:
            workspace = await asyncio.to_thread(self._open, directory)
            async with self._checkpoints.lock(workspace):
                for checkpoint in await self._checkpoints.undoable(workspace):
                    changes = await self._checkpoints.changes(checkpoint, workspace)
                    plan = await asyncio.to_thread(_plan, checkpoint, changes, workspace)
                    if plan.files and not _only_caches(plan):
                        if self._guard and (why := await self._guard(checkpoint.session_id)):
                            # Skipping it would undo something older underneath it instead.
                            raise UndoError(why)
                        return plan
        except (CheckpointError, WorkspaceError) as exc:
            raise UndoError(str(exc)) from None
        except OSError as exc:
            raise UndoError(exc.strerror or type(exc).__name__) from None
        except SQLAlchemyError as exc:
            raise UndoError(f"the database failed: {type(exc).__name__}") from None
        return None

    async def apply(self, plan: UndoPlan, *, overwrite: bool) -> UndoResult:
        """Undo what the user was shown. Once started, this finishes even if cancelled.

        Files that have changed since are left alone, unless the user said to `overwrite`
        them. Raises `UndoError`.
        """
        work = asyncio.create_task(self._apply(plan, overwrite))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait([work])
            raise

    async def leave(self, plan: UndoPlan) -> None:
        """Keep the files as they are, so that earlier operations can be undone instead."""
        try:
            await self._record(plan, {}, {file.path for file in plan.files})
        except SQLAlchemyError as exc:
            raise UndoError(f"the database failed: {type(exc).__name__}") from None

    async def preview_step(
        self,
        directory: Path,
        sessions: Sequence[str],
        only: Collection[str] | None = None,
        expected: Collection[str] = (),
    ) -> StepUndoPlan:
        """What undoing everything the sessions changed would do. Changes nothing.

        Every file is looked at before anything is undone. Raises `UndoError` if any of what
        they changed is no longer known, including any of the `expected` paths, so that only
        some of it can't be undone unawares.
        """
        try:
            workspace = await asyncio.to_thread(self._open, directory)
            async with self._checkpoints.lock(workspace):
                return await self._preview_step(workspace, sessions, only, expected)
        except (CheckpointError, WorkspaceError) as exc:
            raise UndoError(str(exc)) from None
        except OSError as exc:
            raise UndoError(exc.strerror or type(exc).__name__) from None
        except SQLAlchemyError as exc:
            raise UndoError(f"the database failed: {type(exc).__name__}") from None

    async def apply_step(
        self, plan: StepUndoPlan, *, overwrite: bool, details: Mapping[str, object]
    ) -> UndoResult:
        """Undo what the user was shown, recording `details` in the audit log first.

        Refused, with nothing changed, if anything is no longer as the user was shown. Files that
        had changed already are left alone, unless the user said to `overwrite` them. Once
        started, this finishes even if cancelled. Raises `UndoError`.
        """
        work = asyncio.create_task(self._apply_step(plan, overwrite, details))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait([work])
            raise

    async def _preview_step(
        self,
        workspace: Workspace,
        sessions: Sequence[str],
        only: Collection[str] | None,
        expected: Collection[str] = (),
    ) -> StepUndoPlan:
        combined, known = await self._checkpoints.combine(sessions, workspace, only)
        if missing := sorted(set(expected) - known):
            raise UndoError(
                "what it did to "
                + ", ".join(missing[:5])
                + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
                + " is no longer saved, so none of it can be undone"
            )
        files = await asyncio.to_thread(_step_files, combined, workspace)
        chosen = {file.path for file in files}
        return StepUndoPlan(
            workspace=workspace.root,
            sessions=tuple(sessions),
            files=files,
            combined=tuple(c for c in combined if c.path in chosen),
            only=None if only is None else frozenset(only),
        )

    async def _apply_step(
        self, plan: StepUndoPlan, overwrite: bool, details: Mapping[str, object]
    ) -> UndoResult:
        start = monotonic()
        try:
            workspace = await asyncio.to_thread(self._open, plan.workspace)
            async with self._checkpoints.lock(workspace):
                now = await self._preview_step(workspace, plan.sessions, plan.only)
                if not now.same_as(plan):
                    raise UndoError(
                        "the files have changed since you were shown what would be undone, so "
                        "nothing was undone. Look again"
                    )
                entry = self._step_audit_entry(plan, overwrite, details)
                try:
                    await self._audit.record_decision(entry)
                except Exception as exc:
                    raise UndoError(
                        f"it can't be recorded in the audit log ({type(exc).__name__}), "
                        "so nothing was changed"
                    ) from exc
                result = await asyncio.to_thread(
                    _Restoration(plan.files, workspace, self._checkpoints, overwrite).run
                )
                outcome = ExecutionResult(
                    call_id=entry.id,
                    tool_name="undo_step",
                    status=ExecutionStatus.SUCCESS
                    if len(result.done) == len(plan.files)
                    else ExecutionStatus.ERROR,
                    error=None
                    if len(result.done) == len(plan.files)
                    else (
                        f"{len(plan.files) - len(result.done)} of {len(plan.files)} files "
                        "were left as they are"
                    ),
                    duration_seconds=monotonic() - start,
                )
                try:
                    await self._record_step(plan, set(result.done))
                    await self._audit.record_result(entry.id, outcome)
                except Exception:
                    # What was put back is now as it was before, so it won't be undone again.
                    logger.exception("Could not record an undo")
            return result
        except (CheckpointError, WorkspaceError) as exc:
            raise UndoError(str(exc)) from None
        except OSError as exc:
            raise UndoError(exc.strerror or type(exc).__name__) from None
        except SQLAlchemyError as exc:
            raise UndoError(f"the database failed: {type(exc).__name__}") from None

    def _step_audit_entry(
        self, plan: StepUndoPlan, overwrite: bool, details: Mapping[str, object]
    ) -> AuditEntry:
        newest = plan.combined[-1].sources[-1][0] if plan.combined else None
        record = {
            **details,
            "sessions": list(plan.sessions),
            "only": sorted(plan.only)[:_MAX_AUDITED] if plan.only is not None else None,
            "overwrite": overwrite,
            "files": len(plan.files),
            "paths": [file.path for file in plan.files[:_MAX_AUDITED]],
            "changed_since": [file.path for file in plan.conflicts[:_MAX_AUDITED]],
            "interrupted": [file.path for file in plan.interrupted[:_MAX_AUDITED]],
        }
        return AuditEntry(
            task_id=newest.task_id if newest else plan.sessions[-1],
            session_id=plan.sessions[-1],
            origin=self._origin.value,
            tool="undo_step",
            arguments=json.dumps(record),
            decision=AuditDecision.ALLOWED,
            decided_by=DecidedBy.USER.value,
        )

    async def _record_step(self, plan: StepUndoPlan, done: set[str]) -> None:
        """Mark what was put back, so that it isn't undone again."""
        restored: dict[str, tuple[Checkpoint, list[Change]]] = {}
        for combined in plan.combined:
            for checkpoint, change in combined.sources:
                _, changes = restored.setdefault(checkpoint.id, (checkpoint, []))
                if combined.path in done:
                    changes.append(change.model_copy(update={"status": ChangeStatus.RESTORED}))
        for checkpoint, changes in restored.values():
            if not changes:
                continue
            everything = await self._checkpoints.changes(checkpoint, self._open(plan.workspace))
            left = {c.path for c in everything if c.status is ChangeStatus.PENDING} - {
                c.path for c in changes
            }
            status = CheckpointStatus.UNDONE if not left else checkpoint.status
            await self._checkpoints.update(checkpoint, status, changes)

    def _open(self, directory: Path) -> Workspace:
        if self._origin is not TaskOrigin.CLI:
            raise UndoError("only the terminal can undo changes to files")
        if self._permissions.permission_rule(Permission.FILESYSTEM_WRITE) is PermissionRule.DENY:
            raise UndoError("your settings say that Derrick may not change files")
        return Workspace(directory)

    async def _apply(self, plan: UndoPlan, overwrite: bool) -> UndoResult:
        start = monotonic()
        try:
            workspace = await asyncio.to_thread(self._open, plan.checkpoint.workspace)
        except WorkspaceError as exc:
            raise UndoError(str(exc)) from None
        try:
            async with self._checkpoints.lock(workspace):
                entry = self._audit_entry(plan, overwrite)
                try:
                    await self._audit.record_decision(entry)
                except Exception as exc:
                    raise UndoError(
                        f"it can't be recorded in the audit log ({type(exc).__name__}), "
                        "so nothing was changed"
                    ) from exc
                result = await asyncio.to_thread(self._restore, plan, workspace, overwrite)
                problems = len(result.failed)
                outcome = ExecutionResult(
                    call_id=plan.checkpoint.id,
                    tool_name="undo",
                    status=ExecutionStatus.ERROR if problems else ExecutionStatus.SUCCESS,
                    error=f"{problems} of {len(plan.files)} files failed" if problems else None,
                    duration_seconds=monotonic() - start,
                )
                try:
                    await self._record(plan, dict(result.failed), {path for path, _ in result.kept})
                    await self._audit.record_result(entry.id, outcome)
                except Exception:
                    # Undoing again would find nothing left to do, so this does no harm.
                    logger.exception("Could not record an undo")
            return result
        except CheckpointError as exc:
            raise UndoError(str(exc)) from None

    def _audit_entry(self, plan: UndoPlan, overwrite: bool) -> AuditEntry:
        checkpoint = plan.checkpoint
        details = {
            "checkpoint": checkpoint.id,
            "operation": checkpoint.operation_id,
            "overwrite": overwrite,
            "files": len(plan.files),
            "paths": [file.path for file in plan.files[:_MAX_AUDITED]],
        }
        return AuditEntry(
            task_id=checkpoint.task_id,
            session_id=checkpoint.session_id,
            origin=self._origin.value,
            tool="undo",
            arguments=json.dumps(details),
            decision=AuditDecision.ALLOWED,
            decided_by=DecidedBy.USER.value,
        )

    async def _record(self, plan: UndoPlan, failed: dict[str, str], kept: set[str]) -> None:
        changes = [
            file.change.model_copy(
                update={"status": ChangeStatus.KEPT if file.path in kept else ChangeStatus.RESTORED}
            )
            for file in plan.files
            if file.path not in failed
        ]
        status = CheckpointStatus.UNDONE
        if failed:
            # If it was interrupted, it stays so: what's left still isn't known to be its own.
            status = plan.checkpoint.status
        await self._checkpoints.update(plan.checkpoint, status, changes)

    def _restore(self, plan: UndoPlan, workspace: Workspace, overwrite: bool) -> UndoResult:
        return _Restoration(plan.files, workspace, self._checkpoints, overwrite).run()


def _only_caches(plan: UndoPlan) -> bool:
    """Whether an operation changed nothing but caches, as running the tests does.

    Undoing it would bring back nothing anyone wrote, and hide what came before it.
    """
    return all(_CACHES.intersection(file.path.split("/")) for file in plan.files)


def _step_files(combined: Sequence[Combined], workspace: Workspace) -> tuple[UndoFile, ...]:
    """What undoing would do to each path, and whether it changed since the step changed it."""
    tree = Tree(workspace)
    files: list[UndoFile] = []
    for change in combined:
        try:
            now = tree.state(change.path, identify_file)
        except PermissionError:
            now = change.after  # checked again after making its directory readable
        if now == change.before:
            continue  # already as it was
        if change.before is None:
            action = UndoAction.REMOVE
        else:
            action = UndoAction.BRING_BACK if now is None else UndoAction.RESTORE
        conflict = change.interrupted or change.gap or now != change.after
        net = Change(path=change.path, before=change.before, after=change.after)
        files.append(UndoFile(change.path, action, conflict, net, now, change.interrupted))
    return tuple(files)


def _plan(checkpoint: Checkpoint, changes: list[Change], workspace: Workspace) -> UndoPlan:
    tree = Tree(workspace)
    files: list[UndoFile] = []
    for change in changes:
        if change.status is not ChangeStatus.PENDING:
            continue
        try:
            now = tree.state(change.path, identify_file)
        except PermissionError:
            now = change.after  # checked again after making its directory readable
        if now == change.before:
            continue
        if change.before is None:
            action = UndoAction.REMOVE
        else:
            action = UndoAction.BRING_BACK if now is None else UndoAction.RESTORE
        conflict = checkpoint.status is CheckpointStatus.OPEN or now != change.after
        files.append(UndoFile(change.path, action, conflict, change, now))
    return UndoPlan(checkpoint, tuple(files))


class _Restoration:
    """Changes one file at a time, in an order that works, and carries on after failures."""

    def __init__(
        self,
        files: Sequence[UndoFile],
        workspace: Workspace,
        checkpoints: Checkpoints,
        overwrite: bool,
    ) -> None:
        self._files = files
        self._tree = Tree(workspace)
        self._contents = checkpoints.contents
        self._result = UndoResult()
        self._settled: set[str] = set()
        self._opened: dict[str, Entry] = {}
        """Directories whose permissions had to change first."""
        self._overwrite = overwrite

    def run(self) -> UndoResult:
        files: list[UndoFile] = []
        for file in self._files:
            if file.conflict and not self._overwrite:
                self._keep(file, _INTERRUPTED if file.interrupted else _CHANGED)
            else:
                files.append(file)
        outside_in = sorted(files, key=lambda file: file.path.count("/"))
        inside_out = outside_in[::-1]

        for file in outside_in:
            self._try(file, self._open_directory)
        for file in inside_out:
            self._try(file, self._clear)
        for file in outside_in:
            self._try(file, self._make_directory)
        for file in outside_in:
            self._try(file, self._put)
        for file in inside_out:
            self._try(file, self._finish)
        return self._result

    def _try(self, file: UndoFile, step: Callable[[UndoFile], None]) -> None:
        if file.path in self._settled:
            return
        try:
            step(file)
        except (DamagedError, WorkspaceError) as exc:
            self._fail(file, str(exc))
        except OSError as exc:
            self._fail(file, exc.strerror or type(exc).__name__)

    def _open_directory(self, file: UndoFile) -> None:
        """Make sure a directory's files can be reached."""
        now = file.now
        if now is None or now.kind != "directory" or now.mode & 0o700 == 0o700:
            return
        if self._unchanged(file, now):
            opened = now.model_copy(update={"mode": now.mode | 0o700})
            self._tree.set_directory_mode(file.path, opened.mode)
            self._opened[file.path] = opened

    def _clear(self, file: UndoFile) -> None:
        """Remove what shouldn't be there."""
        before, now = file.change.before, file.now
        # A file or link replacing another does so in one step instead, in `_put`.
        replaced = before is not None and _is(before, "directory") == _is(now, "directory")
        if now is None or replaced or not self._unchanged(file, self._opened.get(file.path, now)):
            return
        try:
            self._tree.remove(file.path)
        except OSError:
            if not _is(now, "directory"):
                raise
            self._keep(file, "it has other files in it")
            return
        if before is None:
            self._done(file)

    def _make_directory(self, file: UndoFile) -> None:
        before = file.change.before
        if _is(before, "directory") and not _is(file.now, "directory"):
            if file.now is None and not self._unchanged(file, file.now):
                return
            self._tree.make_directory(file.path)

    def _put(self, file: UndoFile) -> None:
        before, now = file.change.before, file.now
        if before is None or before.kind == "directory":
            return
        # If a directory was in the way, `_clear` has removed it.
        expected = None if _is(now, "directory") else now
        if not self._unchanged(file, expected):
            return
        if before.kind == "link":
            self._tree.put_link(file.path, before.content)
        else:
            self._tree.put_file(
                file.path, before.mode, lambda to: self._contents.copy(before.content, to)
            )
        self._done(file)

    def _finish(self, file: UndoFile) -> None:
        before = file.change.before
        if before is not None and before.kind == "directory":
            self._tree.set_directory_mode(file.path, before.mode)
            self._done(file)

    def _unchanged(self, file: UndoFile, expected: Entry | None) -> bool:
        """Whether a file is still what the user was shown. If not, it's left alone."""
        now = self._tree.state(file.path, identify_file)
        if now == expected:
            return True
        if now == file.change.before:
            self._done(file)
        else:
            self._keep(file, _CHANGED)
        return False

    def _done(self, file: UndoFile) -> None:
        self._settled.add(file.path)
        self._result.done.append(file.path)

    def _keep(self, file: UndoFile, why: str) -> None:
        self._settled.add(file.path)
        self._result.kept.append((file.path, why))

    def _fail(self, file: UndoFile, why: str) -> None:
        self._settled.add(file.path)
        self._result.failed.append((file.path, why))


def _is(entry: Entry | None, kind: str) -> bool:
    return entry is not None and entry.kind == kind
