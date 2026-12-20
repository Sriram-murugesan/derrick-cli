"""Showing plans.

Most of a plan was written by a model that may have read hostile text, so everything from it is
cleaned before it is shown, and anything that looks like a secret is removed again.
"""

from collections.abc import Iterable, Sequence
from datetime import datetime

from derrick_engine.contracts import Plan, PlanStatus, RiskLevel, StepRun, StepStatus, StepUndone
from derrick_engine.planning import expires_at
from derrick_engine.sandbox import remove_secrets
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from derrick_cli.text import clean

RISK_STYLES = {RiskLevel.LOW: "green", RiskLevel.MEDIUM: "yellow", RiskLevel.HIGH: "bold red"}
STATUS_STYLES = {
    PlanStatus.DRAFT: "yellow",
    PlanStatus.APPROVED: "green",
    PlanStatus.REJECTED: "red",
    PlanStatus.IN_PROGRESS: "cyan",
    PlanStatus.COMPLETED: "green",
}
STEP_STYLES = {
    StepStatus.RUNNING: "cyan",
    StepStatus.VERIFYING: "bold cyan",
    StepStatus.DONE: "green",
    StepStatus.FAILED: "red",
    StepStatus.BLOCKED: "yellow",
}
_CHANGES = {"modify": "change", "create": "create", "delete": "delete"}


def safe(text: str) -> str:
    return clean(remove_secrets(text))


def short_id(plan: Plan) -> str:
    return plan.id[:8]


def status(plan: Plan) -> Text:
    return Text(plan.status.value.replace("_", " "), STATUS_STYLES.get(plan.status, "dim"))


def risk(level: RiskLevel) -> Text:
    return Text(level.value, RISK_STYLES[level])


def step_style(status: StepStatus) -> str:
    return STEP_STYLES.get(status, "dim")


def progress_table(plan: Plan, runs: Sequence[StepRun]) -> RenderableType:
    """How carrying out a plan has got on, step by step."""
    titles = {step.id: step.title for step in plan.draft.steps}
    table = Table(box=None, pad_edge=False)
    for heading in ("", "Step", "Status", "Attempts", "Note"):
        table.add_column(heading)
    for number, run in enumerate(runs, 1):
        state = Text(run.status.value, step_style(run.status))
        if run.out_of_scope:
            state.append(", changed other files", "bold yellow")
        if run.undone is StepUndone.PARTLY:
            state.append(", partly undone", "bold yellow")
        elif run.undone is StepUndone.COMPLETELY:
            state.append(", undone", "dim")
        elif run.outside_undone is StepUndone.PARTLY:
            state.append(", other files partly undone", "bold yellow")
        elif run.outside_undone is StepUndone.COMPLETELY:
            state.append(", other files undone", "dim")
        table.add_row(
            f"{number}.",
            Text(f"{safe(titles.get(run.step_id, run.step_id))} [{safe(run.step_id)}]"),
            state,
            str(run.attempts) if run.attempts else "",
            Text(safe(run.note or ""), "dim"),
        )
    title = Text(f"Plan {short_id(plan)}: ", "bold")
    title.append_text(status(plan))
    return Group(title, table)


def plans_table(plans: Sequence[Plan]) -> Table:
    table = Table(box=None, pad_edge=False)
    for heading in ("ID", "Version", "Status", "Risk", "Made", "Expires", "Goal"):
        table.add_column(heading)
    for plan in plans:
        expires = expires_at(plan)
        table.add_row(
            short_id(plan),
            str(plan.version),
            status(plan),
            risk(plan.risk),
            f"{plan.created_at.astimezone():%Y-%m-%d %H:%M}",
            f"{expires.astimezone():%Y-%m-%d}" if expires else "",
            Text(safe(plan.draft.goal)),
        )
    return table


def summary(plan: Plan) -> RenderableType:
    """Enough to decide on: what it is for, its risk, and anything that stops approval."""
    lines = [
        _field("Plan", Text(f"{short_id(plan)}, version {plan.version}")),
        _field("Goal", Text(safe(plan.draft.goal))),
        _field("Status", status(plan)),
        _field("Risk", risk(plan.risk)),
        _field("Steps", Text(str(len(plan.order)))),
    ]
    if plan.has_blocking_questions:
        lines.append(Text("It has questions that must be answered first.", "yellow"))
    return Group(*lines)


def show_plan(plan: Plan, now: datetime) -> RenderableType:
    """The whole plan, as Derrick kept it."""
    draft = plan.draft
    parts: list[RenderableType] = [_header(plan, now)]
    if draft.summary:
        parts += [Text(), Text(safe(draft.summary))]

    parts += _section("Requirements")
    for requirement in draft.requirements:
        line = Text(f"{safe(requirement.id)}  ", "bold")
        line.append(safe(requirement.text))
        if requirement.source.value == "inferred":
            line.append("  (inferred: check you want this)", "dim")
        parts.append(line)

    parts += _section("Done when")
    for criterion in draft.criteria:
        line = Text(f"{safe(criterion.id)}  ", "bold")
        line.append(safe(criterion.text))
        line.append(f"  (covers {_names(criterion.covers)})", "dim")
        parts.append(line)

    parts += _section("Steps, in order")
    steps = {step.id: step for step in draft.steps}
    risks = {item.step: item for item in plan.risks}
    for number, step_id in enumerate(plan.order, 1):
        step = steps[step_id]
        step_risk = risks[step_id]
        line = Text(f"{number}. ", "bold")
        line.append(f"{safe(step.title)} ", "bold")
        line.append(f"[{safe(step.id)}] ", "dim")
        line.append_text(risk(step_risk.level))
        rows = [line]
        if step.detail:
            rows.append(_indented(Text(safe(step.detail))))
        if step.depends_on:
            rows.append(_indented(_field("After", Text(_names(step.depends_on)))))
        for impact in step.files:
            change = _CHANGES.get(impact.change.value, impact.change.value)
            rows.append(_indented(_field(change.capitalize(), Text(safe(impact.path)))))
        rows.append(_indented(_field("Meets", Text(_names(step.satisfies)))))
        for check in step.verification:
            rows.append(_indented(_field("Check", Text(safe(check)))))
        for reason in step_risk.reasons:
            rows.append(_indented(_field("Risk", Text(safe(reason)))))
        parts += rows

    if draft.questions:
        parts += _section("Questions")
        for question in draft.questions:
            line = Text("• ")
            if question.blocking:
                line.append("must be answered: ", "bold yellow")
            line.append(safe(question.text))
            parts.append(line)

    if plan.warnings:
        parts += _section("Warnings")
        parts += [Text(f"! {safe(warning)}", "yellow") for warning in plan.warnings]
    return Group(*parts)


def _header(plan: Plan, now: datetime) -> RenderableType:
    title = Text(safe(plan.draft.goal), "bold")
    lines: list[RenderableType] = [
        title,
        _field("Plan", Text(f"{plan.id}, version {plan.version}")),
        _field("Status", status(plan)),
        _field("Risk", risk(plan.risk).append("  worked out by Derrick", "dim")),
        _field("Model", Text(safe(f"{plan.model.provider}/{plan.model.model}"))),
        _field("Project", Text(safe(str(plan.workspace)))),
        _field("Made", Text(f"{plan.created_at.astimezone():%Y-%m-%d %H:%M}")),
    ]
    expires = expires_at(plan)
    if plan.status is PlanStatus.DRAFT and expires is not None:
        left = expires - now
        lines.append(
            _field(
                "Expires",
                Text(f"{expires.astimezone():%Y-%m-%d %H:%M}, unless approved")
                if left.total_seconds() > 0
                else Text("now", "yellow"),
            )
        )
    if plan.decided_at is not None:
        lines.append(_field("Decided", Text(f"{plan.decided_at.astimezone():%Y-%m-%d %H:%M}")))
    if plan.supersedes:
        lines.append(_field("Replaces", Text(plan.supersedes[:8])))
    lines.append(_field("Git", Text(_git(plan))))
    return Group(*lines)


def _git(plan: Plan) -> str:
    git = plan.git
    if git is None:
        return "not used"
    where = safe(git.branch) if git.branch else "no branch"
    commit = safe(git.head[:12]) if git.head else "no commits yet"
    dirty = f", {len(git.dirty)} uncommitted file{'s' if len(git.dirty) != 1 else ''}"
    return f"{where} at {commit}{dirty if git.dirty else ''}"


def _field(label: str, value: Text) -> Text:
    line = Text(f"{label:<10}", "dim")
    line.append_text(value)
    return line


def _indented(text: Text) -> Text:
    line = Text("   ")
    line.append_text(text)
    return line


def _section(title: str) -> list[RenderableType]:
    return [Text(), Text(title, "bold underline")]


def _names(ids: Iterable[str]) -> str:
    return ", ".join(safe(item) for item in ids)
