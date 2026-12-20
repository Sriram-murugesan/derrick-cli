"""Plans for changing a project, and the facts about a project they are checked against.

A model writes a `PlanDraft`. `derrick_engine.planning` checks it against `RepositoryFacts` and
works out each step's risk; the result is kept as a `Plan`. A plan is only a proposal: approving it
allows nothing, and every change still needs permission when it is made.
"""

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self

from pydantic import AwareDatetime, Field, StringConstraints, field_validator

from derrick_engine.contracts._base import Contract, NonEmptyStr, new_id, utc_now
from derrick_engine.contracts.model import ModelRef
from derrick_engine.contracts.repository import GitBaseline, RelativePath

MAX_STEPS = 30
MAX_FILES_PER_STEP = 50

StepId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
"""Names a requirement, criterion or step, such as "add-tests"."""
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @property
    def rank(self) -> int:
        return _RISK_RANK[self]

    @staticmethod
    def highest(*levels: "RiskLevel") -> "RiskLevel":
        return max(levels, key=lambda level: level.rank, default=RiskLevel.LOW)


_RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


class FileChange(StrEnum):
    MODIFY = "modify"
    CREATE = "create"
    DELETE = "delete"


class FileImpact(Contract):
    path: RelativePath
    change: FileChange


class RequirementSource(StrEnum):
    STATED = "stated"
    """The user asked for it."""
    INFERRED = "inferred"
    """The model thinks it is needed. The user should check."""


class Requirement(Contract):
    id: StepId
    text: ShortText
    source: RequirementSource


class Question(Contract):
    text: ShortText
    blocking: bool
    """True if the plan can't be approved until it is answered."""


class Criterion(Contract):
    """How to tell that requirements are met."""

    id: StepId
    text: ShortText
    covers: tuple[StepId, ...] = Field(min_length=1)
    """The requirements it shows are met."""


class PlanStepDraft(Contract):
    id: StepId
    title: ShortText
    detail: LongText = ""
    depends_on: tuple[StepId, ...] = ()
    files: tuple[FileImpact, ...] = Field(default=(), max_length=MAX_FILES_PER_STEP)
    satisfies: tuple[StepId, ...] = Field(min_length=1)
    """The criteria this step helps meet."""
    verification: tuple[ShortText, ...] = Field(default=(), max_length=10)
    """How to check it, such as a command. Only text: never run without permission."""
    risk: RiskLevel
    """The model's own estimate. Derrick's rules may raise it, never lower it."""
    risk_reason: ShortText


class PlanDraft(Contract):
    """What a model proposes. Unchecked until `derrick_engine.planning` checks it."""

    goal: ShortText
    summary: LongText = ""
    requirements: tuple[Requirement, ...] = Field(min_length=1, max_length=50)
    questions: tuple[Question, ...] = Field(default=(), max_length=20)
    criteria: tuple[Criterion, ...] = Field(min_length=1, max_length=50)
    steps: tuple[PlanStepDraft, ...] = Field(min_length=1, max_length=MAX_STEPS)


class StepRisk(Contract):
    step: StepId
    level: RiskLevel
    reasons: tuple[ShortText, ...] = Field(min_length=1)


class PlanStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    """Stopped by the user. A step that fails waits for the user to decide, so a plan never
    ends by itself as failed."""

    @property
    def is_terminal(self) -> bool:
        return not PLAN_TRANSITIONS[self]


PLAN_TRANSITIONS: dict[PlanStatus, frozenset[PlanStatus]] = {
    PlanStatus.DRAFT: frozenset(
        {PlanStatus.APPROVED, PlanStatus.REJECTED, PlanStatus.SUPERSEDED, PlanStatus.EXPIRED}
    ),
    PlanStatus.APPROVED: frozenset({PlanStatus.IN_PROGRESS, PlanStatus.CANCELLED}),
    PlanStatus.IN_PROGRESS: frozenset({PlanStatus.COMPLETED, PlanStatus.CANCELLED}),
    PlanStatus.REJECTED: frozenset(),
    PlanStatus.SUPERSEDED: frozenset(),
    PlanStatus.EXPIRED: frozenset(),
    PlanStatus.COMPLETED: frozenset(),
    PlanStatus.CANCELLED: frozenset(),
}


class StepStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    """Every step it depends on is done."""
    RUNNING = "running"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"
    """It can't go on, for example because a file it changes was changed by someone else."""
    SKIPPED = "skipped"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return not STEP_TRANSITIONS[self]


STEP_TRANSITIONS: dict[StepStatus, frozenset[StepStatus]] = {
    StepStatus.PENDING: frozenset(
        {StepStatus.READY, StepStatus.BLOCKED, StepStatus.SKIPPED, StepStatus.CANCELLED}
    ),
    StepStatus.READY: frozenset(
        {StepStatus.RUNNING, StepStatus.BLOCKED, StepStatus.SKIPPED, StepStatus.CANCELLED}
    ),
    StepStatus.RUNNING: frozenset(
        {StepStatus.VERIFYING, StepStatus.FAILED, StepStatus.BLOCKED, StepStatus.CANCELLED}
    ),
    # Blocked when the user undoes it instead of checking it.
    StepStatus.VERIFYING: frozenset(
        {StepStatus.DONE, StepStatus.FAILED, StepStatus.BLOCKED, StepStatus.CANCELLED}
    ),
    # Trying again needs the user's say-so, which is the interface's job.
    StepStatus.FAILED: frozenset({StepStatus.READY, StepStatus.SKIPPED, StepStatus.CANCELLED}),
    StepStatus.BLOCKED: frozenset({StepStatus.READY, StepStatus.SKIPPED, StepStatus.CANCELLED}),
    StepStatus.DONE: frozenset(),
    StepStatus.SKIPPED: frozenset(),
    StepStatus.CANCELLED: frozenset(),
}


class InvalidPlanTransitionError(ValueError):
    """A plan or step was moved to a status it cannot reach from its current one."""


def check_step_transition(current: StepStatus, new: StepStatus) -> StepStatus:
    """Return `new`, or raise `InvalidPlanTransitionError`."""
    if new not in STEP_TRANSITIONS[current]:
        raise InvalidPlanTransitionError(f"a step cannot go from {current} to {new}")
    return new


_DECISIONS = frozenset({PlanStatus.APPROVED, PlanStatus.REJECTED})


class Plan(Contract):
    """A checked plan, as kept."""

    id: NonEmptyStr = Field(default_factory=new_id)
    version: int = Field(default=1, ge=1)
    supersedes: NonEmptyStr | None = None
    """The plan this one revises."""
    workspace: Path
    session_id: NonEmptyStr
    task_id: NonEmptyStr
    model: ModelRef
    git: GitBaseline | None
    draft: PlanDraft
    order: tuple[StepId, ...] = Field(min_length=1)
    """The steps, in an order that respects their dependencies."""
    risks: tuple[StepRisk, ...] = Field(min_length=1)
    warnings: tuple[ShortText, ...] = Field(default=(), max_length=20)
    """What Derrick found worth telling the user about the project, such as Git being unusable."""
    status: PlanStatus = PlanStatus.DRAFT
    created_at: AwareDatetime = Field(default_factory=utc_now)
    decided_at: AwareDatetime | None = None
    """When the user approved or rejected it."""

    @field_validator("workspace")
    @classmethod
    def _workspace_is_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("workspace must be an absolute path")
        return value

    @property
    def risk(self) -> RiskLevel:
        return RiskLevel.highest(*(risk.level for risk in self.risks))

    @property
    def has_blocking_questions(self) -> bool:
        return any(question.blocking for question in self.draft.questions)

    def with_status(self, status: PlanStatus, when: datetime) -> Self:
        """Return a copy in the new status, or raise `InvalidPlanTransitionError`.

        `when` is recorded if the change is the user's decision.
        """
        if status not in PLAN_TRANSITIONS[self.status]:
            raise InvalidPlanTransitionError(f"a plan cannot go from {self.status} to {status}")
        if status is PlanStatus.APPROVED and self.has_blocking_questions:
            raise InvalidPlanTransitionError("a plan with unanswered questions can't be approved")
        changes: dict[str, object] = {"status": status}
        if status in _DECISIONS:
            if when.tzinfo is None:
                raise ValueError("when must include a time zone")
            changes["decided_at"] = when
        return self.model_copy(update=changes)


MAX_STEP_FAILURES = 3
"""Failed attempts at a step before it can only be skipped, or the plan stopped.

Only attempts where the model had its chance and didn't finish count: it said the step failed, it
stopped without saying, it ran out of turns or time, or the user said the result wasn't done. A
refused permission, the user stopping it, a provider failing, or changes outside the step don't.
"""
MAX_PATHS_KEPT = 500


class StepScope(Contract):
    """The one step of an approved plan that an execute task carries out."""

    plan_id: NonEmptyStr
    step_id: StepId
    files: frozenset[RelativePath] = Field(default=frozenset(), max_length=MAX_FILES_PER_STEP)
    """The only files the task may change by name. What commands change is checked afterwards."""


class StepOutcome(StrEnum):
    DONE = "done"
    FAILED = "failed"


class StepReport(Contract):
    """What the model said about its attempt. The user decides whether the step is done."""

    outcome: StepOutcome
    summary: LongText


class StepUndone(StrEnum):
    """How much of what a step changed the user undid."""

    COMPLETELY = "completely"
    PARTLY = "partly"
    """Some files were left as they are, because they changed since or couldn't be changed."""


class StepAttempt(Contract):
    """One attempt at a step. Each has a session of its own, which its checkpoints carry."""

    plan_id: NonEmptyStr
    step_id: StepId
    session_id: NonEmptyStr
    number: int = Field(ge=1)
    started_at: AwareDatetime


class StepRun(Contract):
    """How carrying out one step of a plan is going."""

    plan_id: NonEmptyStr
    step_id: StepId
    position: int = Field(ge=0)
    """Where it comes in the plan's order."""
    status: StepStatus = StepStatus.PENDING
    revision: int = Field(default=0, ge=0)
    """Goes up with every change, so that two changes can't overwrite each other."""
    attempts: int = Field(default=0, ge=0)
    failures: int = Field(default=0, ge=0)
    """Attempts that count towards `MAX_STEP_FAILURES`."""
    session_id: NonEmptyStr | None = None
    """Of the latest attempt. Each attempt has a session of its own."""
    report: StepReport | None = None
    changed: tuple[NonEmptyStr, ...] = Field(default=(), max_length=MAX_PATHS_KEPT)
    """Files any attempt at it changed, as far as is known: each attempt adds to them, so that
    undoing the step can find everything it changed."""
    more_changed: int = Field(default=0, ge=0)
    """Changed files beyond those listed."""
    out_of_scope: tuple[NonEmptyStr, ...] = Field(default=(), max_length=MAX_PATHS_KEPT)
    """Changed files the step didn't name, which the user hasn't yet looked at. Nothing goes on
    until they decide."""
    accepted: tuple[NonEmptyStr, ...] = Field(default=(), max_length=MAX_PATHS_KEPT)
    """Changes outside the step that the user chose to keep."""
    note: ShortText | None = None
    """Why it is blocked or failed."""
    undone: StepUndone | None = None
    """Whether the user undid everything it changed, since its latest attempt."""
    outside_undone: StepUndone | None = None
    """Whether the user undid what it changed in files it doesn't name, since its latest
    attempt, keeping the rest."""
    left: tuple[NonEmptyStr, ...] = Field(default=(), max_length=MAX_PATHS_KEPT)
    """Files the latest undo left as they are."""
    updated_at: AwareDatetime = Field(default_factory=utc_now)

    @property
    def can_retry(self) -> bool:
        return self.failures < MAX_STEP_FAILURES

    def with_status(self, status: StepStatus, when: datetime, **changes: object) -> Self:
        """Return a changed copy, or raise `InvalidPlanTransitionError`."""
        if status is not self.status:
            check_step_transition(self.status, status)
        if when.tzinfo is None:
            raise ValueError("when must include a time zone")
        return self.model_copy(
            update={"status": status, "revision": self.revision + 1, "updated_at": when, **changes}
        )
