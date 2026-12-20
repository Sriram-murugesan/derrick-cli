"""Undoing a plan's step, and recovering from one interrupted: the real runtime, sandbox,
checkpoints, audit log and Git, and a fake provider over HTTP.

Undoing a step puts each file back as the step found it, which is how earlier steps left it. It
looks at every file before changing any, refuses if any of what the step changed is no longer
known, never overwrites what changed since without the user saying so, is recorded in the audit
log first, and says when it only partly undid the step. Doing it again changes nothing more.
"""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from derrick_engine.checkpoints import Checkpoint, CheckpointStatus, StepUndoPlan
from derrick_engine.checkpoints.records import KEPT_PER_WORKSPACE
from derrick_engine.config import Config, PermissionRule
from derrick_engine.contracts import (
    Permission,
    PermissionDecision,
    PlanStatus,
    StepStatus,
    StepUndone,
    TaskOrigin,
)
from derrick_engine.execution import UndoError
from derrick_engine.host import open_engine
from derrick_engine.runs import Decision, PlanRunner, RunError, UndoChoice
from derrick_engine.sandbox import Sandbox, Workspace

from tests.integration.test_carrying_out import (
    OPENAI,
    Answers,
    World,
    step,
    world,
)

pytestmark = pytest.mark.anyio
ORIGINAL = "print('hi')\n"


class Choose:
    """The user, shown what undoing would do."""

    def __init__(self, choice: UndoChoice = UndoChoice.UNCHANGED_ONLY, then: Any = None) -> None:
        self.choice = choice
        self.then = then
        self.shown: list[StepUndoPlan] = []

    async def __call__(self, plan: StepUndoPlan) -> UndoChoice:
        self.shown.append(plan)
        if self.then is not None:
            self.then()
        return self.choice


def write(w: World, content: str, path: str = "app.py") -> Any:
    return w.call("write_file", path=path, content=content)


async def run_writing(w: World, plan: Any, *contents: str, outcome: str = "done") -> Any:
    w.answer(*(write(w, c) for c in contents), w.finish(outcome), OPENAI.text("Done."))
    return await w.step(plan)


async def undo_entries(w: World) -> list[dict[str, Any]]:
    found = []
    for attempt in await w.steps.attempts(*(await _only_plan(w))):
        found += [
            json.loads(entry.arguments) | {"_decided_by": entry.decided_by}
            for entry in await w.audit.recent(50, attempt.session_id)
            if entry.tool == "undo_step"
        ]
    return found


async def _only_plan(w: World) -> tuple[str, str]:
    (plan,) = await w.plans.for_workspace(w.workspace.resolve())
    runs = await w.steps.steps(plan.id)
    return plan.id, runs[-1].step_id


async def chat_changes(w: World, count: int) -> None:
    """A busy chat in the same project, each change with a checkpoint of its own."""
    workspace = Workspace(w.workspace)
    for number in range(count):
        checkpoint = Checkpoint(
            operation_id=f"chat-{number}",
            task_id="chat",
            session_id="chat",
            workspace=workspace.root,
            tool="write_file",
            subject="chat.txt",
            whole=False,
        )
        async with w.checkpoints.lock(workspace):
            await w.checkpoints.begin(checkpoint, workspace, ["chat.txt"])
            (w.workspace / "chat.txt").write_text(str(number))
            await w.checkpoints.finish(checkpoint, workspace)


async def statuses(w: World, session_id: str | None) -> set[CheckpointStatus]:
    assert session_id is not None
    return {c.status for c in await w.checkpoints._records.for_session(session_id)}


def app(w: World) -> str:
    return (w.workspace / "app.py").read_text()


async def test_undo_leaves_earlier_steps_alone(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved(step(), step("again", depends_on=["greet"]))
        await run_writing(w, plan, "print('one')\n")
        await w.runner.decide(plan.id, "greet", Decision.CONFIRM)
        await run_writing(w, plan, "print('two')\n")

        choose = Choose()
        outcome = await w.runner.undo_step(plan.id, "again", only_outside=False, choose=choose)

        assert app(w) == "print('one')\n"  # as the first step left it, not as it was before
        [shown] = choose.shown
        assert [(f.path, f.conflict) for f in shown.files] == [("app.py", False)]
        assert outcome.result.done == ["app.py"]
        run = outcome.run
        assert (run.status, run.undone, run.left) == (StepStatus.BLOCKED, StepUndone.COMPLETELY, ())
        assert run.note == "its changes were undone"
        first, _ = await w.steps.steps(plan.id)
        assert first.status is StepStatus.DONE

        # Recorded before anything changed, with what the user saw and chose.
        [entry] = await undo_entries(w)
        attempts = await w.steps.attempts(plan.id, "again")
        assert entry == {
            "plan": plan.id,
            "step": "again",
            "attempts": 1,
            "scope": "the whole step",
            "choice": "unchanged_only",
            "sessions": [attempts[0].session_id],
            "only": None,
            "overwrite": False,
            "files": 1,
            "paths": ["app.py"],
            "changed_since": [],
            "interrupted": [],
            "_decided_by": "user",
        }


async def test_undo_covers_every_attempt(tmp_path: Path, sandbox: Sandbox) -> None:
    files = [{"path": "app.py", "change": "modify"}, {"path": "new.py", "change": "create"}]
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved(step(files=files))
        w.answer(
            write(w, "print('first')\n"),
            w.finish("failed", "Not yet."),
            OPENAI.text("Couldn't."),
        )
        failed = await w.step(plan)
        assert failed.status is StepStatus.FAILED
        await w.runner.decide(plan.id, "greet", Decision.RETRY)
        w.answer(
            write(w, "print('second')\n"),
            write(w, "x = 1\n", "new.py"),
            w.finish(),
            OPENAI.text("Done."),
        )
        await w.step(plan)
        attempts = await w.steps.attempts(plan.id, "greet")
        assert [a.number for a in attempts] == [1, 2]
        assert len({a.session_id for a in attempts}) == 2

        choose = Choose()
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)

        assert app(w) == ORIGINAL  # as before the first attempt, not the second
        assert not (w.workspace / "new.py").exists()
        assert sorted(outcome.result.done) == ["app.py", "new.py"]
        assert outcome.run.undone is StepUndone.COMPLETELY


async def test_files_changed_since_are_left_alone(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        await run_writing(w, plan, "print('step')\n")
        (w.workspace / "app.py").write_text("print('mine')\n")

        choose = Choose(UndoChoice.UNCHANGED_ONLY)
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)

        assert app(w) == "print('mine')\n"
        assert [f.conflict for f in choose.shown[0].files] == [True]
        assert outcome.result.kept == [("app.py", "it has changed since")]
        run = outcome.run
        # Partly undone, and the record says so.
        assert (run.status, run.undone, run.left) == (
            StepStatus.BLOCKED,
            StepUndone.PARTLY,
            ("app.py",),
        )
        assert run.note == "its changes were partly undone: 1 file(s) left as they are"

        # Only when the user says so is what changed since lost.
        again = await w.runner.undo_step(
            plan.id, "greet", only_outside=False, choose=Choose(UndoChoice.OVERWRITE)
        )
        assert app(w) == ORIGINAL
        assert (again.run.undone, again.run.left) == (StepUndone.COMPLETELY, ())
        first, second = await undo_entries(w)
        assert (first["overwrite"], second["overwrite"]) == (False, True)
        assert first["changed_since"] == ["app.py"]


async def test_choosing_nothing_changes_nothing(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('step')\n")
        outcome = await w.runner.undo_step(
            plan.id, "greet", only_outside=False, choose=Choose(UndoChoice.NOTHING)
        )
        assert app(w) == "print('step')\n"
        assert outcome.run == before
        assert await undo_entries(w) == []


async def test_changed_while_deciding_undoes_nothing(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('step')\n")

        def edit() -> None:
            (w.workspace / "app.py").write_text("print('meanwhile')\n")

        with pytest.raises(RunError, match="changed since you were shown"):
            await w.runner.undo_step(
                plan.id, "greet", only_outside=False, choose=Choose(UndoChoice.OVERWRITE, edit)
            )
        assert app(w) == "print('meanwhile')\n"
        (run,) = await w.steps.steps(plan.id)
        assert run == before
        assert await undo_entries(w) == []


async def test_expired_checkpoints_undo_nothing(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('one')\n", "print('two')\n")
        oldest, _ = await w.checkpoints._records.for_session(before.session_id)
        await w.checkpoints._records.expire([oldest])
        choose = Choose()
        with pytest.raises(RunError, match="expired, so none of it can be undone"):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)
        assert choose.shown == []  # never offered
        assert app(w) == "print('two')\n"
        assert (await w.steps.steps(plan.id)) == [before]


async def test_a_missing_checkpoint_undoes_nothing(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('one')\n")
        with closing(sqlite3.connect(tmp_path / "derrick.db")) as connection, connection:
            connection.execute("DELETE FROM checkpoints WHERE session_id = ?", (before.session_id,))
        with pytest.raises(RunError, match=re.escape("app.py is no longer saved")):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        assert app(w) == "print('one')\n"


async def test_interrupted_changes_need_the_user_to_say_so(
    tmp_path: Path, sandbox: Sandbox
) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('step')\n")
        [checkpoint] = await w.checkpoints._records.for_session(before.session_id)
        # As if Derrick had been stopped while it was writing.
        await w.checkpoints._records.update(checkpoint, CheckpointStatus.OPEN)

        choose = Choose(UndoChoice.UNCHANGED_ONLY)
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)
        [file] = choose.shown[0].files
        assert (file.conflict, file.interrupted) == (True, True)
        assert app(w) == "print('step')\n"  # unchanged since, but not known to be the step's
        assert outcome.result.kept == [
            (
                "app.py",
                "an operation that changed it was interrupted, so it may hold others' changes",
            )
        ]
        assert outcome.run.undone is StepUndone.PARTLY

        again = await w.runner.undo_step(
            plan.id, "greet", only_outside=False, choose=Choose(UndoChoice.OVERWRITE)
        )
        assert app(w) == ORIGINAL
        assert again.run.undone is StepUndone.COMPLETELY
        assert (await undo_entries(w))[0]["interrupted"] == ["app.py"]


async def test_undoing_only_what_it_changed_outside(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        w.answer(
            write(w, "print('step')\n"),
            w.call("run_command", command="echo changed > notes.md && echo new > extra.txt"),
            w.finish(),
            OPENAI.text("Done."),
        )
        run = await w.step(plan)
        assert sorted(run.out_of_scope) == ["extra.txt", "notes.md"]
        with pytest.raises(RunError, match="keep or undo them first"):
            await w.runner.decide(plan.id, "greet", Decision.CONFIRM)

        choose = Choose()
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=True, choose=choose)

        assert sorted(f.path for f in choose.shown[0].files) == ["extra.txt", "notes.md"]
        assert (w.workspace / "notes.md").read_text() == "notes\n"
        assert not (w.workspace / "extra.txt").exists()
        assert app(w) == "print('step')\n"  # what it may change is kept
        after = outcome.run
        assert (after.status, after.out_of_scope) == (StepStatus.VERIFYING, ())
        assert after.note == "its changes to files it doesn't name were undone"
        progress = await w.runner.decide(plan.id, "greet", Decision.CONFIRM)
        assert progress.plan.status is PlanStatus.COMPLETED


async def test_what_can_be_undone(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved(step(), step("again", depends_on=["greet"]))
        with pytest.raises(RunError, match="the plan is approved, not being carried out"):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        await w.runner.start(plan.id)
        with pytest.raises(RunError, match=re.escape("is pending. Only the step waiting")):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        w.answer(w.finish(), OPENAI.text("Done."))
        await w.step(plan)
        with pytest.raises(RunError, match="changed no files, so there is nothing to undo"):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        with pytest.raises(RunError, match="no changes outside the step"):
            await w.runner.undo_step(plan.id, "greet", only_outside=True, choose=Choose())
        await w.runner.decide(plan.id, "greet", Decision.CONFIRM)
        # Confirmed steps are final.
        with pytest.raises(RunError, match=re.escape("is done. Only the step waiting")):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())

        await run_writing(w, plan, "print('two')\n")
        async with w.runner._locked(plan.id):
            with pytest.raises(RunError, match="another Derrick is carrying out this plan"):
                await w.runner.undo_step(plan.id, "again", only_outside=False, choose=Choose())
        await w.runner.stop(plan.id)
        with pytest.raises(RunError, match="the plan is cancelled"):
            await w.runner.undo_step(plan.id, "again", only_outside=False, choose=Choose())
        assert app(w) == "print('two')\n"


async def test_undo_needs_file_writes_allowed(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        await run_writing(w, plan, "print('step')\n")
        w.undo._permissions._rules = {Permission.FILESYSTEM_WRITE: PermissionRule.DENY}
        with pytest.raises(RunError, match="may not change files"):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        assert app(w) == "print('step')\n"


async def test_doing_it_again_changes_nothing_more(
    tmp_path: Path, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Derrick stopped after putting the files back, before recording it in the step."""
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('step')\n")

        async def stopped(*arguments: Any) -> Any:
            raise RuntimeError("stopped")

        with monkeypatch.context() as patch:
            patch.setattr(PlanRunner, "_undone", stopped)
            with pytest.raises(RuntimeError):
                await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        assert app(w) == ORIGINAL
        assert (await w.steps.steps(plan.id)) == [before]  # not yet recorded in the step

        (w.workspace / "app.py").write_text(ORIGINAL)  # nothing else changed it
        choose = Choose()
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)
        assert choose.shown == []  # nothing left to undo, so nothing asked
        assert outcome.plan is None
        assert (outcome.run.status, outcome.run.undone) == (
            StepStatus.BLOCKED,
            StepUndone.COMPLETELY,
        )
        assert len(await undo_entries(w)) == 1  # the files were changed once

        again = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)
        assert again.plan is None
        assert app(w) == ORIGINAL
        assert len(await undo_entries(w)) == 1


async def test_retrying_after_an_undo_is_a_fresh_attempt(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        first = await run_writing(w, plan, "print('step')\n")
        await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        await w.runner.decide(plan.id, "greet", Decision.RETRY)

        w.answer(
            write(w, "hacked", "notes.md"),
            write(w, "print('again')\n"),
            w.finish(),
            OPENAI.text("Done."),
        )
        answers = Answers([PermissionDecision.ALLOW_ONCE])
        second = await w.step(plan, answers)

        assert second.session_id != first.session_id
        assert (second.undone, second.left, second.attempts) == (None, (), 2)
        # The same files only, and asked again, as config says.
        assert (w.workspace / "notes.md").read_text() == "notes\n"
        assert [event.call.name for event in answers.asked] == ["write_file"]
        assert app(w) == "print('again')\n"


async def test_interrupted_after_saying_done_is_never_done(
    tmp_path: Path, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Derrick stopped after the model reported the step done, before the attempt was judged."""
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved(step(), step("later", depends_on=["greet"]))

        async def died(self: PlanRunner, plan: Any, step: Any, run: Any, attempt: Any) -> Any:
            return run

        with monkeypatch.context() as patch:
            patch.setattr(PlanRunner, "_settle", died)
            await run_writing(w, plan, "print('step')\n")
        (left, _) = await w.steps.steps(plan.id)
        assert left.status is StepStatus.RUNNING
        assert left.report is not None and left.report.outcome.value == "done"

        progress = await w.runner.start(plan.id)
        recovered = progress.steps[0]
        assert recovered.status is StepStatus.BLOCKED
        assert recovered.note == "Derrick was stopped while it was being carried out"
        assert progress.deciding == recovered
        assert progress.next_step is None or progress.next_step.step_id == "later"
        with pytest.raises(RunError, match="isn't waiting to be checked"):
            await w.runner.decide(plan.id, "greet", Decision.CONFIRM)
        with pytest.raises(RunError, match="Retry it, skip it, or stop"):
            await w.step(plan)
        # Opening it again recovers nothing twice.
        again = await w.runner.start(plan.id)
        assert again.steps[0] == recovered


async def test_chat_undo_refuses_a_plan_steps_change(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        await run_writing(w, plan, "print('step')\n")
        with pytest.raises(UndoError, match=f"derrick plans run {plan.id[:8]}"):
            await w.undo.preview(w.workspace)

        # Once the plan is no longer being carried out, undoing works as before.
        await w.runner.stop(plan.id)
        preview = await w.undo.preview(w.workspace)
        assert preview is not None and [f.path for f in preview.files] == ["app.py"]
        await w.undo.apply(preview, overwrite=False)
        assert app(w) == ORIGINAL


async def test_an_edit_between_attempts_is_not_lost(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        await run_writing(w, plan, "print('first')\n", outcome="failed")
        (w.workspace / "app.py").write_text("print('mine')\n")  # between the attempts
        await w.runner.decide(plan.id, "greet", Decision.RETRY)
        await run_writing(w, plan, "print('second')\n")

        choose = Choose(UndoChoice.UNCHANGED_ONLY)
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=choose)
        # As the step left it, but something else changed it in between, so it isn't undone.
        assert [f.conflict for f in choose.shown[0].files] == [True]
        assert app(w) == "print('second')\n"
        assert outcome.run.undone is StepUndone.PARTLY


async def test_nothing_is_undone_unless_it_can_be_recorded(
    tmp_path: Path, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('step')\n")

        async def broken(*arguments: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(w.audit, "record_decision", broken)
        with pytest.raises(RunError, match="can't be recorded in the audit log"):
            await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        assert app(w) == "print('step')\n"
        assert (await w.steps.steps(plan.id)) == [before]


async def test_what_was_undone_is_never_offered_again(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        await run_writing(w, plan, "print('step')\n")
        await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        await w.runner.stop(plan.id)
        (w.workspace / "app.py").write_text("print('mine')\n")
        # Its checkpoint is marked undone, so undoing in a chat can't put it back again.
        assert await w.undo.preview(w.workspace) is None
        assert app(w) == "print('mine')\n"


async def test_a_busy_chat_cant_make_a_step_impossible_to_undo(
    tmp_path: Path, sandbox: Sandbox
) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('one')\n", "print('two')\n")
        await chat_changes(w, KEPT_PER_WORKSPACE + 10)

        assert await statuses(w, before.session_id) == {CheckpointStatus.UNDOABLE}
        chat = await w.checkpoints._records.for_session("chat")
        assert sum(c.status is CheckpointStatus.UNDOABLE for c in chat) == KEPT_PER_WORKSPACE
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=False, choose=Choose())
        assert outcome.run.undone is StepUndone.COMPLETELY
        assert app(w) == ORIGINAL


async def test_once_a_plan_ends_its_checkpoints_expire_as_usual(
    tmp_path: Path, sandbox: Sandbox
) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        before = await run_writing(w, plan, "print('one')\n")
        await chat_changes(w, KEPT_PER_WORKSPACE)
        assert await statuses(w, before.session_id) == {CheckpointStatus.UNDOABLE}
        await w.runner.stop(plan.id)
        await chat_changes(w, 1)
        assert await statuses(w, before.session_id) == {CheckpointStatus.EXPIRED}


async def test_undoing_only_outside_is_recorded(tmp_path: Path, sandbox: Sandbox) -> None:
    async with world(OPENAI, tmp_path, sandbox) as w:
        plan = await w.approved()
        w.answer(
            write(w, "print('step')\n"),
            w.call("run_command", command="echo changed > notes.md"),
            w.finish(),
            OPENAI.text("Done."),
        )
        await w.step(plan)
        outcome = await w.runner.undo_step(plan.id, "greet", only_outside=True, choose=Choose())
        assert (outcome.run.outside_undone, outcome.run.undone) == (StepUndone.COMPLETELY, None)

        await w.runner.decide(plan.id, "greet", Decision.NOT_DONE)
        await w.runner.decide(plan.id, "greet", Decision.RETRY)
        w.answer(w.finish(), OPENAI.text("Done."))
        again = await w.step(plan)
        assert again.outside_undone is None  # it was about the attempt before


async def test_the_engine_keeps_plan_steps_checkpoints(private_home: Path) -> None:
    async with open_engine(Config(), TaskOrigin.CLI) as engine:
        keep = engine.runs._checkpoints._keep
        assert keep is not None
        assert await keep() == set()  # asked of the plans, none of which is in progress
