"""Checks a model's plan against the project, so mistakes go back to the model to fix."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from derrick_engine.contracts import (
    FileChange,
    GitState,
    PlanDraft,
    PlanStepDraft,
    RepositoryFacts,
    StepRisk,
)
from derrick_engine.planning.risk import assess
from derrick_engine.sandbox import remove_secrets


@dataclass(frozen=True)
class Problem:
    """Something wrong with a plan. Its text is meant for the model that wrote it."""

    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.where}: {self.message}"


@dataclass(frozen=True)
class CheckedPlan:
    draft: PlanDraft
    """With anything that looks like a secret removed."""
    order: tuple[str, ...]
    risks: tuple[StepRisk, ...]
    warnings: tuple[str, ...]
    """Worth telling the user, but not wrong."""


def check(draft: PlanDraft, facts: RepositoryFacts) -> CheckedPlan | tuple[Problem, ...]:
    """Check a plan, returning it ready to keep, or every problem found.

    Deterministic: the same plan and facts always give the same answer, in the same order.
    """
    draft = _without_secrets(draft)
    problems = [*_check_ids(draft), *_check_links(draft), *_check_files(draft, facts)]
    order, cycle = _order(draft.steps)
    if cycle:
        problems.append(
            Problem("steps", f"these depend on each other in a circle: {', '.join(cycle)}")
        )
    if problems:
        return tuple(problems)
    return CheckedPlan(
        draft=draft,
        order=order,
        risks=tuple(assess(step, facts) for step in draft.steps),
        warnings=tuple(_warnings(draft, facts)),
    )


def _without_secrets(draft: PlanDraft) -> PlanDraft:
    """Plans are kept and shown, so must not repeat a secret the model read."""

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return remove_secrets(value)
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [clean(item) for item in value]
        return value

    return PlanDraft.model_validate(clean(draft.model_dump(mode="json")))


def _check_ids(draft: PlanDraft) -> Iterator[Problem]:
    """Every name is used once, so that references are never ambiguous."""
    seen: dict[str, str] = {}
    named = (
        *(("requirements", item.id) for item in draft.requirements),
        *(("criteria", item.id) for item in draft.criteria),
        *(("steps", item.id) for item in draft.steps),
    )
    for kind, name in named:
        if name in seen:
            yield Problem(kind, f"{name!r} is used more than once (also in {seen[name]})")
        else:
            seen[name] = kind


def _check_links(draft: PlanDraft) -> Iterator[Problem]:
    requirements = {item.id for item in draft.requirements}
    criteria = {item.id for item in draft.criteria}
    steps = {item.id for item in draft.steps}

    for criterion in draft.criteria:
        for name in criterion.covers:
            if name not in requirements:
                yield Problem(f"criterion {criterion.id}", f"covers {name!r}, not a requirement")
    for step in draft.steps:
        for name in step.depends_on:
            if name == step.id:
                yield Problem(f"step {step.id}", "depends on itself")
            elif name not in steps:
                yield Problem(f"step {step.id}", f"depends on {name!r}, not a step")
        for name in step.satisfies:
            if name not in criteria:
                yield Problem(f"step {step.id}", f"satisfies {name!r}, not a criterion")

    covered = {name for criterion in draft.criteria for name in criterion.covers}
    for requirement in draft.requirements:
        if requirement.id not in covered:
            yield Problem(f"requirement {requirement.id}", "no criterion shows it is met")
    satisfied = {name for step in draft.steps for name in step.satisfies}
    for criterion in draft.criteria:
        if criterion.id not in satisfied:
            yield Problem(f"criterion {criterion.id}", "no step meets it")


def _check_files(draft: PlanDraft, facts: RepositoryFacts) -> Iterator[Problem]:
    for step in draft.steps:
        seen: set[str] = set()
        for impact in step.files:
            where = f"step {step.id}"
            if impact.path in seen:
                yield Problem(where, f"lists {impact.path} more than once")
            seen.add(impact.path)
            exists = impact.path in facts.files
            if impact.change is FileChange.CREATE and exists:
                yield Problem(where, f"{impact.path} already exists, so would be modified")
            elif impact.change is not FileChange.CREATE and not exists and facts.complete:
                verb = "modified" if impact.change is FileChange.MODIFY else "deleted"
                yield Problem(where, f"{impact.path} doesn't exist, so can't be {verb}")


def _order(steps: Sequence[PlanStepDraft]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Steps in dependency order, keeping the plan's own order where it can, and any in a cycle.

    Dependencies that aren't steps are ignored here; `_check_links` reports them.
    """
    names = [step.id for step in steps]
    waiting = {
        step.id: {name for name in step.depends_on if name in names and name != step.id}
        for step in steps
    }
    order: list[str] = []
    while waiting:
        ready = next((name for name in names if name in waiting and not waiting[name]), None)
        if ready is None:
            return tuple(order), tuple(name for name in names if name in waiting)
        order.append(ready)
        del waiting[ready]
        for needs in waiting.values():
            needs.discard(ready)
    return tuple(order), ()


def _warnings(draft: PlanDraft, facts: RepositoryFacts) -> Iterator[str]:
    if facts.git_state is GitState.NOT_A_REPOSITORY:
        yield (
            "This folder isn't a Git repository, so changes can't be compared with a commit, "
            "and there is no history to go back to."
        )
    elif facts.git_state is GitState.UNAVAILABLE:
        yield (
            "Git couldn't be used safely here, so it isn't known which files have changes you "
            "haven't committed, and the risk of changing them may be higher than shown."
        )
    if not facts.complete:
        yield "The project is too large to look at completely, so some files weren't checked."
    if any(question.blocking for question in draft.questions):
        yield "Some questions must be answered before this plan can be approved."
