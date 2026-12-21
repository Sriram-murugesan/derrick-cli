"""Tools for plans. They look at the project, save a draft, or report on a step, and change
nothing.

A plan is saved only through `submit_plan`, which checks it against a fresh look at the project.
Derrick, not the model, decides whether a plan is valid and how risky each step is. A step is
reported on only through `finish_step`, and the user, not the model, decides whether it is done.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from derrick_engine.contracts import (
    Permission,
    Plan,
    PlanDraft,
    StepOutcome,
    StepReport,
    TaskPurpose,
    ToolDefinition,
    utc_now,
)
from derrick_engine.planning import CheckedPlan, check, expires_at
from derrick_engine.plans import PlanError, PlanStore, StepStore
from derrick_engine.repository import inspect, summarize
from derrick_engine.sandbox import Sandbox
from derrick_engine.tools.base import Arguments, Tool, ToolContext, ToolError, ToolOutput

MAX_REJECTED = 3
"""Plans with problems a task may submit. Then it must explain the problems instead."""
MAX_PROBLEMS_SHOWN = 30
_TASKS_REMEMBERED = 1000


class InspectArguments(Arguments):
    pass


class InspectRepository(Tool[InspectArguments]):
    name = "inspect_repository"
    description = (
        "Describe the project: its files, Git state, languages, manifests, frameworks and tests. "
        "Reads no file that may hold secrets, and changes nothing."
    )
    permissions = frozenset({Permission.FILESYSTEM_READ})
    arguments_type = InspectArguments

    def __init__(self, sandbox: Sandbox | None) -> None:
        self._sandbox = sandbox

    async def run(self, arguments: InspectArguments, context: ToolContext) -> ToolOutput:
        profile = await inspect(context.require_workspace(), self._sandbox)
        return ToolOutput(summarize(profile))


class SubmitPlanArguments(Arguments, PlanDraft):
    """A `PlanDraft`, as a tool's arguments."""


class SubmitPlan(Tool[SubmitPlanArguments]):
    name = "submit_plan"
    description = (
        "Submit the plan for the user's goal. Derrick checks it against the project, works out "
        "each step's risk, and saves it as a draft for the user to approve. Changes no files."
    )
    permissions = frozenset({Permission.PLAN_PROPOSE})
    timeout_seconds = 60
    arguments_type = SubmitPlanArguments

    def __init__(
        self,
        sandbox: Sandbox | None,
        plans: PlanStore,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._sandbox = sandbox
        self._plans = plans
        self._clock = clock
        self._rejected: OrderedDict[str, int] = OrderedDict()

    @property
    def definition(self) -> ToolDefinition:
        # Written out in full, as some providers handle references in schemas badly.
        definition = super().definition
        return definition.model_copy(
            update={"input_schema": inline_references(definition.input_schema)}
        )

    async def run(self, arguments: SubmitPlanArguments, context: ToolContext) -> ToolOutput:
        task = context.task
        if task is None or task.purpose is not TaskPurpose.PLAN:
            raise ToolError("only a planning task can submit a plan")
        workspace = context.require_workspace()
        rejected = self._rejected.get(task.id, 0)
        if rejected >= MAX_REJECTED:
            raise ToolError(
                f"{MAX_REJECTED} plans with problems were submitted, so no more are accepted. "
                "Explain the problems to the user instead."
            )
        draft = PlanDraft.model_validate(arguments.model_dump())
        # Always a fresh look, as the project may have changed since the model looked.
        profile = await inspect(workspace, self._sandbox)
        result = check(draft, profile.facts)
        if not isinstance(result, CheckedPlan):
            self._reject(task.id)
            shown = "\n".join(f"- {problem}" for problem in result[:MAX_PROBLEMS_SHOWN])
            more = len(result) - MAX_PROBLEMS_SHOWN
            left = MAX_REJECTED - rejected - 1
            tries = "1 more try" if left == 1 else f"{left} more tries"
            raise ToolError(
                "The plan has problems, so it wasn't saved. "
                + (
                    f"Fix all of them and submit it again ({tries}):\n"
                    if left
                    else "That was the last try: explain the problems to the user.\n"
                )
                + shown
                + (f"\n- and {more} more" if more > 0 else "")
            )
        plan = Plan(
            workspace=workspace.root,
            session_id=task.session_id,
            task_id=task.id,
            model=task.model,
            git=profile.facts.git,
            draft=result.draft,
            order=result.order,
            risks=result.risks,
            warnings=result.warnings,
            created_at=self._clock(),
        )
        try:
            # Once saving starts it finishes, so that what is reported is what was kept.
            saved = await asyncio.shield(self._plans.save(plan))
        except PlanError as exc:
            raise ToolError(str(exc)) from None
        return ToolOutput(_describe(saved))

    def _reject(self, task_id: str) -> None:
        self._rejected[task_id] = self._rejected.get(task_id, 0) + 1
        self._rejected.move_to_end(task_id)
        while len(self._rejected) > _TASKS_REMEMBERED:
            self._rejected.popitem(last=False)


class FinishStepArguments(Arguments):
    outcome: Literal["done", "failed"] = Field(
        description="done if the step is finished, failed if it can't be done"
    )
    summary: str = Field(
        min_length=1,
        max_length=2000,
        description="What you changed and how you checked it, or why the step can't be done.",
    )


class FinishStep(Tool[FinishStepArguments]):
    name = "finish_step"
    description = (
        "Say how carrying out the step went, once it is finished or you can't go on. The user "
        "then checks the result and decides whether the step is done. Changes nothing."
    )
    permissions = frozenset({Permission.PLAN_REPORT})
    arguments_type = FinishStepArguments

    def __init__(self, steps: StepStore) -> None:
        self._steps = steps

    async def run(self, arguments: FinishStepArguments, context: ToolContext) -> ToolOutput:
        task = context.task
        if task is None or task.purpose is not TaskPurpose.EXECUTE or task.step is None:
            raise ToolError("only a task carrying out a plan's step can finish one")
        report = StepReport(outcome=StepOutcome(arguments.outcome), summary=arguments.summary)
        try:
            # Once saving starts it finishes, so that what is reported is what was kept.
            await asyncio.shield(
                self._steps.report(task.step.plan_id, task.step.step_id, task.session_id, report)
            )
        except PlanError as exc:
            raise ToolError(str(exc)) from None
        return ToolOutput(
            "Reported. Now tell the user in a sentence or two what you did, and stop. The user "
            "checks the result and decides whether the step is done."
        )


def _describe(plan: Plan) -> str:
    expires = expires_at(plan)
    lines = [
        f"Saved plan {plan.id} (version {plan.version}) as a draft for the user to approve"
        + (f". It expires on {expires:%Y-%m-%d} if it isn't approved." if expires else "."),
        f"Overall risk, worked out by Derrick: {plan.risk.value}.",
        "Steps, in order: " + ", ".join(plan.order),
        *(f"- {risk.step}: {risk.level.value} ({'; '.join(risk.reasons)})" for risk in plan.risks),
        *(f"Warning: {warning}" for warning in plan.warnings),
    ]
    if plan.has_blocking_questions:
        lines.append(
            "It can't be approved until its blocking questions are answered. Ask the user them."
        )
    lines.append("Now tell the user briefly what the plan does, its risk and any questions.")
    return "\n".join(lines)


def inline_references(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema with each `$ref` to its `$defs` replaced by what it refers to."""
    definitions = schema.get("$defs", {})

    def resolve(value: Any, seen: frozenset[str]) -> Any:
        if isinstance(value, dict):
            reference = value.get("$ref")
            if isinstance(reference, str) and reference.startswith("#/$defs/"):
                name = reference.removeprefix("#/$defs/")
                if name in seen:
                    raise ValueError(f"{name} refers to itself, so can't be written out")
                rest = {key: item for key, item in value.items() if key != "$ref"}
                return resolve({**definitions[name], **rest}, seen | {name})
            return {key: resolve(item, seen) for key, item in value.items() if key != "$defs"}
        if isinstance(value, list):
            return [resolve(item, seen) for item in value]
        return value

    result: dict[str, Any] = resolve(schema, frozenset())
    return result
