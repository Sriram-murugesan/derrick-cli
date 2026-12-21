"""Carrying out an approved plan from the terminal, a step at a time.

The engine decides what may happen; this only shows it and asks. Everything a model wrote, from
the plan's titles to a step's report and the files it named, is cleaned before it is shown, and
a step's report is shown as what the model says, not as what happened. Nothing runs, and no
step is decided about, without the user choosing it here.
"""

from collections.abc import Sequence
from contextlib import suppress

from derrick_engine.contracts import (
    AgentEvent,
    CancelTask,
    ModelCallFailed,
    ModelCallWaiting,
    ModelRef,
    PermissionDecision,
    PermissionRequested,
    Plan,
    PlanStatus,
    PlanStepDraft,
    StepRun,
    StepStatus,
    StepUndone,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    ToolCallRequested,
    ToolExecutionFinished,
)
from derrick_engine.host import Engine, StepUndoPlan
from derrick_engine.runs import (
    Decision,
    Progress,
    RunError,
    StepUndo,
    UndoChoice,
    Watch,
    unmet_reason,
)
from derrick_engine.runtime import CommandError
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.text import Text

from derrick_cli.auth import with_hint
from derrick_cli.input import choose
from derrick_cli.permission import MAX_LINES, ask_permission, show_lines, summarize
from derrick_cli.plan_view import progress_table, safe, short_id, step_style
from derrick_cli.terminal import ORANGE, Terminal
from derrick_cli.text import trying_again, waiting
from derrick_cli.undo import file_lines, one_line

MAX_REPORT_LINES = 20
MAX_PATHS_SHOWN = 20

_LATER = "l"
_STOP = "s"
_FIRST = [("y", "Yes"), (_LATER, "Not now")]


async def run_plan(engine: Engine, terminal: Terminal, plan: Plan, model: ModelRef) -> None:
    """Carry out the plan until it is finished, or the user leaves it for later.

    Raises `RunError` if it can't be carried out now, before asking anything.
    """
    if (reason := engine.runs.cant_run()) is not None:
        raise RunError(reason)
    agreed = False
    if plan.status is PlanStatus.APPROVED:
        # Starting can't be taken back, so it waits until the user says to carry out a step.
        terminal.show(_step_heading(_step(plan, plan.order[0]), attempts=0))
        if await _ask("Start carrying out the plan with this step?", _FIRST) != "y":
            terminal.say("Nothing was changed: the plan hasn't been started.", "dim")
            return
        agreed = True
    progress = await engine.runs.start(plan.id)
    for warning in progress.warnings:
        terminal.say(warning, "yellow")
    terminal.show(progress_table(progress.plan, progress.steps))
    while True:
        progress = await engine.runs.progress(plan.id)
        if progress.plan.status is not PlanStatus.IN_PROGRESS:
            _say_finished(terminal, progress)
            return
        deciding = progress.deciding
        if deciding is not None:
            if not await _decide(engine, terminal, progress, deciding):
                return
            continue
        upcoming = progress.next_step
        if upcoming is None:
            return
        if not await _start_step(engine, terminal, progress, upcoming, model, agreed=agreed):
            return
        agreed = False


async def _start_step(
    engine: Engine,
    terminal: Terminal,
    progress: Progress,
    run: StepRun,
    model: ModelRef,
    *,
    agreed: bool,
) -> bool:
    """Ask before carrying out the next step, unless `agreed` already. Returns whether to go on."""
    plan = progress.plan
    step = _step(plan, run.step_id)
    unmet = progress.unmet(run)
    answer = "y"
    if unmet:
        # What it builds on isn't there, so it can't be carried out: only skipped, or the plan
        # stopped.
        terminal.say()
        terminal.show(_step_heading(step, attempts=run.attempts))
        terminal.say(safe(unmet_reason(run, unmet)) + ".", "yellow")
        answer = await _ask(
            "What now?",
            [
                ("k", "Skip it"),
                (_LATER, "Not now: leave the plan as it is"),
                (_STOP, "Stop carrying out the plan"),
            ],
        )
    elif not agreed:
        terminal.say()
        terminal.show(_step_heading(step, attempts=run.attempts))
        answer = await _ask(
            "Carry it out?",
            [
                ("y", "Yes"),
                ("k", "Skip it"),
                (_LATER, "Not now: leave the plan as it is"),
                (_STOP, "Stop carrying out the plan"),
            ],
        )
    match answer:
        case "y":
            pass
        case "k":
            await engine.runs.decide(plan.id, run.step_id, Decision.SKIP)
            terminal.say(f"Skipped step {safe(run.step_id)}.", "dim")
            return True
        case "s":
            return await _stop(engine, terminal, plan)
        case _:
            _say_later(terminal, plan)
            return False

    async def answer_permission(event: PermissionRequested) -> PermissionDecision:
        terminal.stop_activity()
        try:
            return await ask_permission(
                terminal, event.call, plan.workspace, event.permissions, in_plan=True
            )
        except (KeyboardInterrupt, EOFError):
            # As in a chat: Escape stops the step. It is refused, and recorded as stopped.
            with suppress(CommandError):
                engine.runtime.send(CancelTask(task_id=event.task_id))
            return PermissionDecision.DENY
        finally:
            terminal.start_activity(f"Step {run.step_id}")

    terminal.start_activity(f"Step {run.step_id}")
    try:
        await engine.runs.run_step(
            plan.id, model=model, answer=answer_permission, watch=_watcher(terminal)
        )
    finally:
        terminal.stop_activity()
    return True


def _watcher(terminal: Terminal) -> Watch:
    def watch(event: AgentEvent) -> None:
        match event:
            case ToolCallRequested():
                terminal.say(f"● {summarize(event.call)}")
            case ToolExecutionFinished() if event.result.error:
                terminal.say(event.result.error, "yellow", indent=2)
            case ModelCallFailed() if event.will_retry:
                terminal.say(trying_again(event), "yellow")
            case ModelCallWaiting():
                terminal.say(waiting(event), "yellow")
            case TaskCompleted():
                terminal.say_markdown(event.text, "dim")
            case TaskFailed():
                terminal.error(with_hint(event.message, event.provider_error))
            case TaskCancelled():
                terminal.say("Stopped.", "yellow")
            case _:
                pass

    return watch


async def _decide(engine: Engine, terminal: Terminal, progress: Progress, run: StepRun) -> bool:
    """Ask what to do about a step that is waiting. Returns whether to go on."""
    plan = progress.plan
    terminal.say()
    terminal.show(show_step(_step(plan, run.step_id), run))
    options = _options(run)
    answer = await _ask("What now?", options)
    decision = {
        "c": Decision.CONFIRM,
        "n": Decision.NOT_DONE,
        "r": Decision.RETRY,
        "k": Decision.SKIP,
        "a": Decision.ACCEPT_CHANGES,
    }.get(answer)
    if decision is not None:
        decided = await engine.runs.decide(plan.id, run.step_id, decision)
        if decision is Decision.CONFIRM:
            # The menu is gone and the step's box still says "verifying": say what changed.
            terminal.say(f"Step {safe(run.step_id)} is done.", "green")
            if decided.plan.status is PlanStatus.IN_PROGRESS:
                terminal.show(progress_table(decided.plan, decided.steps))
        return True
    match answer:
        case "u" | "o":
            await _undo(engine, terminal, plan, run, only_outside=answer == "o")
            return True
        case "s":
            return await _stop(engine, terminal, plan)
        case _:
            _say_later(terminal, plan)
            return False


def _options(run: StepRun) -> list[tuple[str, str]]:
    later = (_LATER, "Decide later: leave the plan as it is")
    stop = (_STOP, "Stop carrying out the plan (nothing is undone)")
    if run.out_of_scope:
        return [
            ("a", "Keep the changes to files it doesn't name"),
            ("o", "Undo only those changes"),
            ("u", "Undo everything this step changed"),
            later,
            stop,
        ]
    undo = ("u", "Undo everything this step changed")
    changed = bool(run.changed or run.more_changed)
    if run.status is StepStatus.VERIFYING:
        options = [
            ("c", "It's done (it can't be undone after this)"),
            ("n", "It isn't done"),
        ]
    else:
        options = [("r", "Try it again")] if run.can_retry else []
        options.append(("k", "Skip it"))
    if changed:
        options.append(undo)
    return [*options, later, stop]


async def _undo(
    engine: Engine, terminal: Terminal, plan: Plan, run: StepRun, *, only_outside: bool
) -> None:
    async def ask(preview: StepUndoPlan) -> UndoChoice:
        return await choose_undo(terminal, preview, run.step_id, only_outside=only_outside)

    try:
        outcome = await engine.runs.undo_step(
            plan.id, run.step_id, only_outside=only_outside, choose=ask
        )
    except RunError as exc:
        terminal.error(f"can't undo: {exc}")
        return
    report_undo(terminal, outcome)


async def choose_undo(
    terminal: Terminal, preview: StepUndoPlan, step_id: str, *, only_outside: bool
) -> UndoChoice:
    """Show every file undoing would change, and ask. Overwriting is never the default."""
    what = "its changes to files it doesn't name" if only_outside else "everything it changed"
    title = f"Undo {what}, for step {step_id}"
    lines = file_lines(preview.files)
    limit = MAX_LINES
    while True:
        show_lines(terminal, title, lines, limit)
        if preview.interrupted:
            terminal.say(
                f"{len(preview.interrupted)} of these were changed by something that was "
                "interrupted, so they may also hold changes that aren't the step's. Undoing them "
                "would lose those too.",
                "bold yellow",
            )
        if len(preview.conflicts) > len(preview.interrupted):
            terminal.say(
                "Some of these have changed since the step changed them. Undoing those would "
                "lose the later changes, and they can't be got back.",
                "bold yellow",
            )
        options = _undo_options(preview)
        if len(lines) > limit:
            options.append(("v", f"View all {len(lines)} lines first"))
        answer = await _ask("Undo it?", options)
        if answer == "v":
            limit = len(lines)
            continue
        if answer == "o" and not await _sure_to_overwrite(preview):
            return UndoChoice.NOTHING
        return {
            "y": UndoChoice.UNCHANGED_ONLY,
            "o": UndoChoice.OVERWRITE,
        }.get(answer, UndoChoice.NOTHING)


def _undo_options(preview: StepUndoPlan) -> list[tuple[str, str]]:
    no = ("n", "No, do nothing")
    conflicts = len(preview.conflicts)
    if not conflicts:
        return [("y", "Yes"), no]
    lose = ("o", "All of them, and lose the later changes")
    if conflicts == len(preview.files):
        return [no, lose]
    return [("y", "Only those that haven't changed since"), no, lose]


async def _sure_to_overwrite(preview: StepUndoPlan) -> bool:
    """Ask again: what would be lost can't be got back."""
    count = len(preview.conflicts)
    answer = await _ask(
        f"That loses what changed {count} file(s) since, and it can't be got back. Sure?",
        [("n", "No, do nothing"), ("y", "Yes, lose those changes")],
    )
    return answer == "y"


def report_undo(terminal: Terminal, outcome: StepUndo) -> None:
    result = outcome.result
    if outcome.plan is None:
        terminal.say("Everything it changed is already as it was before.", "dim")
    elif outcome.choice is UndoChoice.NOTHING:
        terminal.say("Nothing was changed.", "dim")
        return
    elif result.done:
        terminal.say(f"Undone: {len(result.done)} file(s) or folder(s).")
    else:
        terminal.say("Nothing was changed.", "yellow")
    for path, why in result.kept:
        terminal.say(f"Left as it is: {one_line(path)} ({why})", "yellow", indent=2)
    for path, why in result.failed:
        terminal.say(f"Failed: {one_line(path)} ({why})", "red", indent=2)
    run = outcome.run
    if run.left:
        terminal.say(
            f"Step {run.step_id} is only partly undone: {len(run.left)} file(s) were left as they "
            "are.",
            "bold yellow",
        )
    elif outcome.plan is not None and outcome.choice is not UndoChoice.NOTHING:
        terminal.say(f"Step {run.step_id} is undone.", "green")


async def _stop(engine: Engine, terminal: Terminal, plan: Plan) -> bool:
    answer = await _ask(
        "Stop carrying out this plan? Nothing is undone, and it can't be started again.",
        [("n", "No"), ("y", "Yes, stop it")],
    )
    if answer != "y":
        return True
    await engine.runs.stop(plan.id)
    return True


async def _ask(question: str, options: Sequence[tuple[str, str]]) -> str:
    """Escape or Ctrl+C at a question leaves the plan for later, rather than stopping Derrick."""
    try:
        return await choose(safe(question), options)
    except KeyboardInterrupt:
        return _LATER


def _say_later(terminal: Terminal, plan: Plan) -> None:
    terminal.say(
        f"Left as it is. To carry on: derrick plans run {short_id(plan)}",
        "dim",
    )


def _say_finished(terminal: Terminal, progress: Progress) -> None:
    terminal.show(progress_table(progress.plan, progress.steps))
    if progress.plan.status is PlanStatus.COMPLETED:
        terminal.say("Every step is done or skipped, so the plan is completed.", "green")
    else:
        terminal.say(f"The plan is {progress.plan.status.value.replace('_', ' ')}.", "yellow")


def _step(plan: Plan, step_id: str) -> PlanStepDraft:
    for step in plan.draft.steps:
        if step.id == step_id:
            return step
    raise RunError(f"the plan has no step {step_id!r}")


def _step_heading(step: PlanStepDraft, *, attempts: int) -> Text:
    heading = Text(f"Step {safe(step.id)}: {safe(step.title)}", "bold")
    if step.files:
        heading.append("\nMay change: ", "dim")
        heading.append(", ".join(one_line(safe(f.path)) for f in step.files[:MAX_PATHS_SHOWN]))
    else:
        heading.append("\nIt names no files, so it may change none.", "dim")
    if attempts:
        heading.append(f"\nAttempt {attempts + 1}", "dim")
    return heading


def show_step(step: PlanStepDraft, run: StepRun) -> RenderableType:
    """A step waiting for the user, with everything model-written cleaned and labelled."""
    parts: list[RenderableType] = []
    status = Text("Status: ", "dim")
    status.append(run.status.value, step_style(run.status))
    if run.undone is StepUndone.PARTLY:
        status.append("  (partly undone)", "bold yellow")
    elif run.undone is StepUndone.COMPLETELY:
        status.append("  (undone)", "dim")
    elif run.outside_undone is StepUndone.PARTLY:
        status.append("  (other files partly undone)", "bold yellow")
    elif run.outside_undone is StepUndone.COMPLETELY:
        status.append("  (other files undone)", "dim")
    status.append(
        f"   Attempts: {run.attempts}, counted as failed: {run.failures}",
        "dim",
    )
    parts.append(status)
    if run.note:
        parts.append(_field("Derrick says", safe(run.note), "yellow"))
    if run.out_of_scope:
        parts.append(
            _paths(
                "Changed files it doesn't name. Decide about these first",
                run.out_of_scope,
                "bold yellow",
            )
        )
    if run.changed:
        parts.append(_paths("Changed", run.changed, "", extra=run.more_changed))
    if run.accepted:
        parts.append(_paths("Kept, though it doesn't name them", run.accepted, "dim"))
    if run.left:
        parts.append(_paths("Left as they are by undoing", run.left, "yellow"))
    if run.report is not None:
        parts.append(_report(run))
    elif run.status is not StepStatus.VERIFYING:
        parts.append(Text("The model didn't say how it went.", "dim"))
    return Panel(
        Group(*parts),
        title=Text(f"Step {safe(step.id)}: {safe(step.title)}"),
        title_align="left",
        border_style=ORANGE,
    )


def _report(run: StepRun) -> Text:
    assert run.report is not None  # noqa: S101 - checked by the caller
    said = "done" if run.report.outcome.value == "done" else "it couldn't be done"
    text = Text(f"What the model says (not checked by Derrick): {said}\n", "bold")
    lines = safe(run.report.summary).splitlines() or [""]
    for line in lines[:MAX_REPORT_LINES]:
        text.append(f"  {line}\n")
    if len(lines) > MAX_REPORT_LINES:
        text.append(f"  … {len(lines) - MAX_REPORT_LINES} more lines\n", "dim")
    text.rstrip()
    return text


def _field(label: str, value: str, style: str) -> Text:
    text = Text(f"{label}: ", "dim")
    text.append(value, style)
    return text


def _paths(label: str, paths: Sequence[str], style: str, *, extra: int = 0) -> Text:
    text = Text(f"{label}:", "dim")
    for path in paths[:MAX_PATHS_SHOWN]:
        text.append(f"\n  {one_line(safe(path))}", style)
    more = len(paths) - MAX_PATHS_SHOWN + extra
    if more > 0:
        text.append(f"\n  … and {more} more", "dim")
    return text
