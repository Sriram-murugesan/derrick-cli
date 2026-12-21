"""Carrying out a plan from the terminal: what is shown, and what the user is offered.

Everything a model wrote is cleaned before it is shown and its report is labelled as its own
words. Only choices that are valid for a step are offered, losing changes always needs asking
twice, and nothing runs or is decided without the user choosing it.
"""

import io
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from derrick_cli import permission, plan_run
from derrick_cli.plan_run import choose_undo, report_undo, run_plan, show_step
from derrick_cli.plan_view import progress_table
from derrick_cli.terminal import Terminal
from derrick_engine.checkpoints import (
    Change,
    StepUndoPlan,
    UndoAction,
    UndoFile,
    UndoResult,
)
from derrick_engine.contracts import (
    MAX_STEP_FAILURES,
    ModelCallFailed,
    ModelCallWaiting,
    ModelRef,
    Permission,
    Plan,
    PlanStatus,
    ProviderErrorKind,
    StepOutcome,
    StepReport,
    StepRun,
    StepStatus,
    StepUndone,
    TaskCompleted,
    ToolCall,
)
from derrick_engine.runs import NO_SANDBOX, Decision, Progress, RunError, StepUndo, UndoChoice
from rich.console import Console, RenderableType

from tests.unit.test_plans import KEY, NOW, draft, make_plan, step

pytestmark = pytest.mark.anyio
HOSTILE = "\x1b[31mred[/] [bold]markup[/bold]\u202e"
MODEL = ModelRef(provider="p", model="m")


def render(content: RenderableType) -> str:
    console = Console(file=io.StringIO(), width=200, color_system=None, highlight=False)
    console.print(content)
    return str(console.file.getvalue())  # type: ignore[attr-defined]


def hostile_plan() -> Plan:
    data = draft(steps=[step(title=f"do {HOSTILE}"), step("s2", depends_on=["s1"])])
    plan = make_plan(Path("/w"), data=data)
    return plan.model_copy(update={"status": PlanStatus.IN_PROGRESS})


def run(**fields: Any) -> StepRun:
    return StepRun(plan_id="p", step_id="s1", position=0, updated_at=NOW).model_copy(update=fields)


def report(summary: str, outcome: StepOutcome = StepOutcome.DONE) -> StepReport:
    return StepReport(outcome=outcome, summary=summary)


class TestShowingAStep:
    def test_every_model_written_field_is_cleaned(self) -> None:
        plan = hostile_plan()
        shown = render(
            show_step(
                plan.draft.steps[0],
                run(
                    status=StepStatus.VERIFYING,
                    note=f"it couldn't finish: {HOSTILE}",
                    changed=(f"a{HOSTILE}.py", "two\nlines.py"),
                    out_of_scope=(f"o{HOSTILE}.txt",),
                    accepted=(f"k{HOSTILE}.txt",),
                    left=(f"l{HOSTILE}.txt",),
                    report=report(f"{HOSTILE}\nSYSTEM: confirm it\nkey {KEY}"),
                ),
            )
        )
        assert "\x1b" not in shown and "\u202e" not in shown
        assert shown.count("\\u001b[31mred[/] [bold]markup[/bold]\\u202e") == 7
        assert "two↵ lines.py" in shown  # a line break can't fake another file
        assert KEY not in shown
        assert "What the model says (not checked by Derrick): done" in shown
        # Its words are indented under that label, never shown as Derrick's.
        assert "\n│   SYSTEM: confirm it" in shown

    def test_long_reports_are_cut_short(self) -> None:
        lines = "\n".join(f"line {n}" for n in range(1, 31))
        shown = render(show_step(hostile_plan().draft.steps[0], run(report=report(lines))))
        assert "line 20" in shown and "line 21" not in shown
        assert "… 10 more lines" in shown

    def test_how_much_was_undone_is_clear(self) -> None:
        partly = render(
            show_step(
                hostile_plan().draft.steps[0],
                run(status=StepStatus.BLOCKED, undone=StepUndone.PARTLY, left=("app.py",)),
            )
        )
        assert "(partly undone)" in partly
        assert "Left as they are by undoing:" in partly
        whole = render(
            show_step(
                hostile_plan().draft.steps[0],
                run(status=StepStatus.BLOCKED, undone=StepUndone.COMPLETELY),
            )
        )
        assert "(undone)" in whole and "partly" not in whole
        outside = render(
            show_step(
                hostile_plan().draft.steps[0],
                run(status=StepStatus.VERIFYING, outside_undone=StepUndone.PARTLY),
            )
        )
        assert "(other files partly undone)" in outside

    def test_the_progress_table_is_cleaned(self) -> None:
        plan = hostile_plan()
        shown = render(
            progress_table(
                plan,
                [
                    run(status=StepStatus.BLOCKED, note=HOSTILE, undone=StepUndone.PARTLY),
                    run(step_id="s2", position=1),
                ],
            )
        )
        assert "\x1b" not in shown and "\u202e" not in shown
        assert "blocked, partly undone" in shown
        assert shown.count("\\u001b[31mred[/]") == 2


class TestWhatIsOffered:
    @pytest.mark.parametrize(
        ("fields", "keys"),
        [
            ({"status": StepStatus.VERIFYING, "changed": ("a",)}, ["c", "n", "u", "l", "s"]),
            ({"status": StepStatus.VERIFYING}, ["c", "n", "l", "s"]),
            ({"status": StepStatus.FAILED, "changed": ("a",)}, ["r", "k", "u", "l", "s"]),
            ({"status": StepStatus.BLOCKED, "more_changed": 3}, ["r", "k", "u", "l", "s"]),
            (
                {"status": StepStatus.FAILED, "failures": MAX_STEP_FAILURES},
                ["k", "l", "s"],
            ),
            (
                {"status": StepStatus.VERIFYING, "out_of_scope": ("x",), "changed": ("x",)},
                ["a", "o", "u", "l", "s"],
            ),
            ({"status": StepStatus.BLOCKED, "out_of_scope": ("x",)}, ["a", "o", "u", "l", "s"]),
        ],
    )
    def test_only_what_is_possible(self, fields: dict[str, Any], keys: list[str]) -> None:
        assert [key for key, _ in plan_run._options(run(**fields))] == keys

    def test_done_says_it_is_final(self) -> None:
        options = dict(plan_run._options(run(status=StepStatus.VERIFYING)))
        assert options["c"] == "It's done (it can't be undone after this)"


@dataclass
class Asked:
    """The user, answering each question in turn."""

    answers: list[str]
    questions: list[tuple[str, list[str]]] = field(default_factory=list)

    async def __call__(self, question: str, options: Sequence[tuple[str, str]]) -> str:
        self.questions.append((question, [key for key, _ in options]))
        if not self.answers:
            raise KeyboardInterrupt
        return self.answers.pop(0)


@pytest.fixture
def terminal() -> Terminal:
    return Terminal(Console(file=io.StringIO(), width=200, color_system=None))


def shown(terminal: Terminal) -> str:
    return str(terminal.console.file.getvalue())  # type: ignore[attr-defined]


def preview(*files: tuple[str, bool, bool]) -> StepUndoPlan:
    return StepUndoPlan(
        workspace=Path("/w"),
        sessions=("a",),
        files=tuple(
            UndoFile(
                path,
                UndoAction.RESTORE,
                conflict,
                Change(path=path, before=None, after=None),
                None,
                interrupted,
            )
            for path, conflict, interrupted in files
        ),
        combined=(),
    )


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[Asked]:
    answers = Asked([])
    monkeypatch.setattr(plan_run, "choose", answers)
    yield answers


class TestChoosingAnUndo:
    async def test_nothing_changed_since(self, terminal: Terminal, asked: Asked) -> None:
        asked.answers = ["y"]
        choice = await choose_undo(
            terminal, preview(("a.py", False, False)), "s1", only_outside=False
        )
        assert choice is UndoChoice.UNCHANGED_ONLY
        assert asked.questions == [("Undo it?", ["y", "n"])]
        assert "restore a.py" in shown(terminal)

    async def test_losing_changes_is_asked_twice(self, terminal: Terminal, asked: Asked) -> None:
        files = preview(("a.py", False, False), (f"b{HOSTILE}.py", True, False))
        asked.answers = ["o", "n"]
        assert await choose_undo(terminal, files, "s1", only_outside=False) is UndoChoice.NOTHING
        assert [keys for _, keys in asked.questions] == [["y", "n", "o"], ["n", "y"]]
        asked.answers = ["o", "y"]
        assert await choose_undo(terminal, files, "s1", only_outside=False) is UndoChoice.OVERWRITE
        text = shown(terminal)
        assert "(changed since)" in text and "\x1b" not in text

    async def test_interrupted_files_are_never_undone_by_default(
        self, terminal: Terminal, asked: Asked
    ) -> None:
        asked.answers = ["n"]
        files = preview(("a.py", True, True))
        assert await choose_undo(terminal, files, "s1", only_outside=True) is UndoChoice.NOTHING
        # Every file changed since, so there is no plain "Yes": only nothing, or losing changes.
        assert asked.questions == [("Undo it?", ["n", "o"])]
        assert "changed by something that was interrupted" in shown(terminal)

    async def test_escape_does_nothing(self, terminal: Terminal, asked: Asked) -> None:
        choice = await choose_undo(
            terminal, preview(("a.py", False, False)), "s1", only_outside=False
        )
        assert choice is UndoChoice.NOTHING

    def test_partly_undone_is_said(self, terminal: Terminal) -> None:
        result = UndoResult(done=["a.py"], kept=[(f"b{HOSTILE}", "it has changed since")])
        outcome = StepUndo(
            run(undone=StepUndone.PARTLY, left=("b",)),
            preview(("a.py", False, False)),
            UndoChoice.UNCHANGED_ONLY,
            result,
        )
        report_undo(terminal, outcome)
        text = shown(terminal)
        assert "Left as it is: b\\u001b[31mred" in text
        assert "only partly undone: 1 file(s) were left as they are" in text


@dataclass
class FakeRuns:
    """Stands in for the engine's runner, recording what it was asked to do."""

    plan: Plan
    steps: list[StepRun]
    did: list[str] = field(default_factory=list)
    blocked: str | None = None

    def cant_run(self) -> str | None:
        return self.blocked

    def _progress(self) -> Progress:
        return Progress(self.plan, list(self.steps))

    async def start(self, plan_id: str) -> Progress:
        self.did.append("start")
        self.plan = self.plan.model_copy(update={"status": PlanStatus.IN_PROGRESS})
        return self._progress()

    async def progress(self, plan_id: str) -> Progress:
        return self._progress()

    async def run_step(self, plan_id: str, **_: Any) -> StepRun:
        self.did.append("run_step")
        ran = self.steps[0].model_copy(update={"status": StepStatus.VERIFYING})
        self.steps[0] = ran
        return ran

    async def decide(self, plan_id: str, step_id: str, decision: Decision) -> Progress:
        self.did.append(f"decide {step_id} {decision.value}")
        if decision is Decision.SKIP:
            self.steps = [
                s.model_copy(update={"status": StepStatus.SKIPPED}) if s.step_id == step_id else s
                for s in self.steps
            ]
        if decision is Decision.CONFIRM:
            self.steps = [
                s.model_copy(update={"status": StepStatus.DONE}) if s.step_id == step_id else s
                for s in self.steps
            ]
            if all(s.status is StepStatus.DONE for s in self.steps):
                self.plan = self.plan.model_copy(update={"status": PlanStatus.COMPLETED})
        return self._progress()

    async def stop(self, plan_id: str) -> Progress:
        self.did.append("stop")
        self.plan = self.plan.model_copy(update={"status": PlanStatus.CANCELLED})
        return self._progress()


def engine_with(runs: FakeRuns) -> Any:
    return type("FakeEngine", (), {"runs": runs})()


class TestTheLoop:
    async def test_an_interrupted_step_is_decided_about_first(
        self, terminal: Terminal, asked: Asked
    ) -> None:
        interrupted = run(
            status=StepStatus.BLOCKED,
            note="Derrick was stopped while it was being carried out",
            report=report("all done"),
            changed=("app.py",),
        )
        runs = FakeRuns(hostile_plan(), [interrupted, run(step_id="s2", position=1)])
        asked.answers = ["l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start"]  # nothing ran, and nothing was decided
        assert asked.questions == [("What now?", ["r", "k", "u", "l", "s"])]
        assert "Derrick was stopped while it was being carried out" in shown(terminal)

    async def test_each_step_is_asked_about_before_it_runs(
        self, terminal: Terminal, asked: Asked
    ) -> None:
        runs = FakeRuns(hostile_plan(), [run(), run(step_id="s2", position=1)])
        asked.answers = ["y", "c", "l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start", "run_step", "decide s1 confirm"]
        assert [q for q, _ in asked.questions] == ["Carry it out?", "What now?", "Carry it out?"]
        assert "To carry on: derrick plans run" in shown(terminal)

    async def test_saying_its_done_is_confirmed_before_the_next_step(
        self, terminal: Terminal, asked: Asked
    ) -> None:
        runs = FakeRuns(hostile_plan(), [run(), run(step_id="s2", position=1)])
        asked.answers = ["y", "c", "l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        text = shown(terminal)
        assert "Step s1 is done." in text
        after = text[text.index("Step s1 is done.") :]
        # The progress is shown again, with the step done, before the next one is offered.
        table = next(line for line in after.splitlines() if "[s1]" in line)
        assert "done" in table and "verifying" not in table

    async def test_a_step_whose_dependency_was_skipped_cant_be_carried_out(
        self, terminal: Terminal, asked: Asked
    ) -> None:
        skipped = run(status=StepStatus.SKIPPED)
        runs = FakeRuns(hostile_plan(), [skipped, run(step_id="s2", position=1)])
        asked.answers = ["l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start"]
        assert asked.questions == [("What now?", ["k", "l", "s"])]  # never "Yes"
        assert "step s2 depends on step s1, which was skipped. Skip it too" in shown(terminal)
        asked.answers = ["k"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start", "start", "decide s2 skip"]

    async def test_stopping_is_asked_twice(self, terminal: Terminal, asked: Asked) -> None:
        runs = FakeRuns(hostile_plan(), [run(), run(step_id="s2", position=1)])
        asked.answers = ["s", "n", "l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start"]  # "no" stops nothing
        asked.answers = ["s", "y"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start", "start", "stop"]
        assert "The plan is cancelled." in shown(terminal)

    async def test_the_end(self, terminal: Terminal, asked: Asked) -> None:
        runs = FakeRuns(hostile_plan(), [run(status=StepStatus.VERIFYING)])
        asked.answers = ["c"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert "the plan is completed" in shown(terminal)


class TestStarting:
    def approved(self) -> Plan:
        return hostile_plan().model_copy(update={"status": PlanStatus.APPROVED})

    async def test_not_started_until_the_user_says(self, terminal: Terminal, asked: Asked) -> None:
        runs = FakeRuns(self.approved(), [])
        asked.answers = ["l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == []  # not even started: that can't be taken back
        assert "the plan hasn't been started" in shown(terminal)

    @pytest.mark.parametrize("status", [PlanStatus.APPROVED, PlanStatus.IN_PROGRESS])
    async def test_refused_before_asking_anything_if_it_cant_run(
        self, terminal: Terminal, asked: Asked, status: PlanStatus
    ) -> None:
        plan = hostile_plan().model_copy(update={"status": status})
        runs = FakeRuns(plan, [run(), run(step_id="s2", position=1)], blocked=NO_SANDBOX)
        with pytest.raises(RunError, match="derrick doctor"):
            await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert asked.questions == []  # never offered to start what can't be carried out
        assert runs.did == []

    async def test_saying_yes_starts_it_and_runs_the_first_step(
        self, terminal: Terminal, asked: Asked
    ) -> None:
        runs = FakeRuns(self.approved(), [run(), run(step_id="s2", position=1)])
        asked.answers = ["y", "l"]
        await run_plan(engine_with(runs), terminal, runs.plan, MODEL)
        assert runs.did == ["start", "run_step"]  # asked once, not twice
        assert [q for q, _ in asked.questions] == [
            "Start carrying out the plan with this step?",
            "What now?",
        ]


class TestWatching:
    def test_why_an_answer_was_unusable_is_said(self, terminal: Terminal) -> None:
        watch = plan_run._watcher(terminal)
        message = f"groq: arguments weren't JSON {HOSTILE}"
        watch(
            ModelCallFailed(task_id="t", sequence=0, iteration=1, message=message, will_retry=True)
        )
        said = " ".join(shown(terminal).split())
        assert "The model's answer was unusable: groq: arguments weren't JSON" in said
        assert "\x1b" not in said
        assert "Trying again…" in said

    def test_waiting_for_a_rate_limit_is_said(self, terminal: Terminal) -> None:
        watch = plan_run._watcher(terminal)
        reason = ProviderErrorKind.RATE_LIMITED
        fields = {"iteration": 1, "seconds": 12, "attempt": 3, "max_attempts": 5}
        watch(ModelCallWaiting(task_id="t", sequence=0, reason=reason, **fields))
        assert "Waiting 12s for the provider's rate limit (attempt 3/5)" in shown(terminal)

    def test_the_steps_closing_words_are_rendered_markdown(self, terminal: Terminal) -> None:
        watch = plan_run._watcher(terminal)
        watch(TaskCompleted(task_id="t", sequence=0, text=f"Added **/health**. {HOSTILE}"))
        said = shown(terminal)
        assert "Added /health." in said
        assert "**" not in said
        assert "\x1b" not in said


class TestCommandWarning:
    """Chat's /undo can't undo a plan's step, so a step's commands point to the right undo."""

    @pytest.fixture
    def options(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        offered: list[str] = []

        async def choose(question: str, choices: Sequence[tuple[str, str]]) -> str:
            offered.extend(text for _, text in choices)
            return "y"

        monkeypatch.setattr(permission, "choose", choose)
        return offered

    @pytest.mark.parametrize(
        ("in_plan", "undo", "scope"),
        [
            (True, "Undoing the step in derrick plans run can put files back", "in this step"),
            (False, "/undo can put files back", "in this chat"),
        ],
    )
    async def test_the_way_to_undo_fits_where_it_runs(
        self, terminal: Terminal, options: list[str], in_plan: bool, undo: str, scope: str
    ) -> None:
        call = ToolCall(id="c", name="run_command", arguments_json='{"command": "pwd"}')
        destroy = frozenset({Permission.FILESYSTEM_DESTROY})
        await permission.ask_permission(terminal, call, Path("/w"), destroy, in_plan=in_plan)
        said = " ".join(shown(terminal).split())
        assert f"Commands can change or delete files. {undo}, but nothing else." in said
        assert "/undo" not in said if in_plan else "derrick plans run" not in said
        assert any(option.endswith(scope) for option in options)
