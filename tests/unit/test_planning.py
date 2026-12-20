"""Plan contracts, checking, risk and expiry. All deterministic: no model, files or clock."""

from datetime import UTC, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from derrick_engine.contracts import (
    PLAN_TRANSITIONS,
    STEP_TRANSITIONS,
    GitBaseline,
    InvalidPlanTransitionError,
    ModelRef,
    Plan,
    PlanDraft,
    PlanStatus,
    PlanStepDraft,
    RepositoryFacts,
    RiskLevel,
    StepRisk,
    StepStatus,
    check_step_transition,
)
from derrick_engine.planning import (
    DRAFT_LIFETIME,
    MANY_FILES,
    CheckedPlan,
    Problem,
    assess,
    check,
    expires_at,
    is_expired,
)
from derrick_engine.sandbox import REMOVED
from pydantic import ValidationError

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def step(id: str = "s1", **fields: Any) -> dict[str, Any]:
    return {
        "id": id,
        "title": f"do {id}",
        "files": [{"path": "src/app.py", "change": "modify"}],
        "satisfies": ["c1"],
        "risk": "low",
        "risk_reason": "small",
    } | fields


def draft(**fields: Any) -> dict[str, Any]:
    return {
        "goal": "Export CSV",
        "requirements": [{"id": "r1", "text": "export CSV", "source": "stated"}],
        "criteria": [{"id": "c1", "text": "a CSV is written", "covers": ["r1"]}],
        "steps": [step()],
    } | fields


def facts(
    *files: str, complete: bool = True, dirty: tuple[str, ...] = (), git: bool = True
) -> RepositoryFacts:
    return RepositoryFacts(
        files=frozenset(files or ("src/app.py",)),
        complete=complete,
        git=GitBaseline(head="abc", branch="main", dirty=frozenset(dirty)) if git else None,
    )


def checked(data: dict[str, Any], repository: RepositoryFacts | None = None) -> CheckedPlan:
    result = check(PlanDraft.model_validate(data), repository or facts())
    assert isinstance(result, CheckedPlan), result
    return result


def problems(data: dict[str, Any], repository: RepositoryFacts | None = None) -> list[str]:
    result = check(PlanDraft.model_validate(data), repository or facts())
    assert isinstance(result, tuple), "expected problems"
    assert all(isinstance(problem, Problem) for problem in result)
    return [str(problem) for problem in result]


def make_plan(status: PlanStatus = PlanStatus.DRAFT, **fields: Any) -> Plan:
    result = checked(fields.pop("data", draft()))
    return Plan(
        workspace=fields.pop("workspace", Path("/project")),
        session_id="s",
        task_id="t",
        model=ModelRef(provider="p", model="m"),
        git=None,
        draft=result.draft,
        order=result.order,
        risks=result.risks,
        status=status,
        created_at=fields.pop("created_at", NOW),
        **fields,
    )


class TestContracts:
    def test_valid_draft(self) -> None:
        assert PlanDraft.model_validate(draft()).steps[0].id == "s1"

    @pytest.mark.parametrize(
        "path",
        [
            "/etc/passwd",
            "../outside.py",
            "src/../../x",
            "./src/a.py",
            "src/",
            ".git/config",
            ".GIT/hooks/pre-commit",
            "src\\a.py",
            "a\x00b",
            "a\nb",
            "",
            "x" * 501,
        ],
    )
    def test_paths_must_stay_inside_the_project(self, path: str) -> None:
        with pytest.raises(ValidationError):
            PlanDraft.model_validate(
                draft(steps=[step(files=[{"path": path, "change": "create"}])])
            )

    @pytest.mark.parametrize("path", ["src/a.py", ".github/workflows/ci.yml", "a b/c.txt", "x.git"])
    def test_ordinary_paths(self, path: str) -> None:
        PlanDraft.model_validate(draft(steps=[step(files=[{"path": path, "change": "create"}])]))

    @pytest.mark.parametrize("name", ["", "Upper", "-lead", "has space", "x" * 33, "a_b"])
    def test_names(self, name: str) -> None:
        with pytest.raises(ValidationError):
            PlanDraft.model_validate(draft(steps=[step(id=name)]))

    @pytest.mark.parametrize(
        "change",
        [
            {"steps": []},
            {"steps": [step(f"s{i}") for i in range(31)]},
            {"requirements": []},
            {"criteria": []},
            {"steps": [step(satisfies=[])]},
            {"steps": [step(files=[{"path": f"f{i}", "change": "create"} for i in range(51)])]},
            {"steps": [step(risk="extreme")]},
            {"goal": "   "},
            {"unknown": 1},
        ],
    )
    def test_limits(self, change: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            PlanDraft.model_validate(draft(**change))

    def test_risk_levels_are_ordered(self) -> None:
        assert RiskLevel.highest() is RiskLevel.LOW
        assert RiskLevel.highest(RiskLevel.MEDIUM, RiskLevel.LOW) is RiskLevel.MEDIUM
        assert RiskLevel.highest(RiskLevel.LOW, RiskLevel.HIGH) is RiskLevel.HIGH


class TestPlanStatus:
    @pytest.mark.parametrize(("current", "new"), list(product(PlanStatus, PlanStatus)))
    def test_every_transition(self, current: PlanStatus, new: PlanStatus) -> None:
        plan = make_plan(current)
        if new in PLAN_TRANSITIONS[current]:
            assert plan.with_status(new, NOW).status is new
        else:
            with pytest.raises(InvalidPlanTransitionError):
                plan.with_status(new, NOW)

    def test_the_table(self) -> None:
        p = PlanStatus
        assert {s: set(n) for s, n in PLAN_TRANSITIONS.items()} == {
            p.DRAFT: {p.APPROVED, p.REJECTED, p.SUPERSEDED, p.EXPIRED},
            p.APPROVED: {p.IN_PROGRESS, p.CANCELLED},
            p.IN_PROGRESS: {p.COMPLETED, p.FAILED, p.CANCELLED},
            p.REJECTED: set(),
            p.SUPERSEDED: set(),
            p.EXPIRED: set(),
            p.COMPLETED: set(),
            p.FAILED: set(),
            p.CANCELLED: set(),
        }

    def test_terminal_statuses(self) -> None:
        terminal = {status for status in PlanStatus if status.is_terminal}
        assert terminal == {
            PlanStatus.REJECTED,
            PlanStatus.SUPERSEDED,
            PlanStatus.EXPIRED,
            PlanStatus.COMPLETED,
            PlanStatus.FAILED,
            PlanStatus.CANCELLED,
        }

    def test_only_a_draft_can_be_decided(self) -> None:
        deciders = {s for s, nexts in PLAN_TRANSITIONS.items() if PlanStatus.APPROVED in nexts}
        assert deciders == {PlanStatus.DRAFT}

    @pytest.mark.parametrize("status", [PlanStatus.APPROVED, PlanStatus.REJECTED])
    def test_decision_time_is_recorded(self, status: PlanStatus) -> None:
        assert make_plan().with_status(status, NOW).decided_at == NOW

    def test_other_changes_record_no_decision(self) -> None:
        assert make_plan().with_status(PlanStatus.EXPIRED, NOW).decided_at is None

    def test_decision_time_needs_a_time_zone(self) -> None:
        with pytest.raises(ValueError, match="time zone"):
            make_plan().with_status(PlanStatus.APPROVED, NOW.replace(tzinfo=None))

    def test_unanswered_questions_stop_approval(self) -> None:
        questions = [{"text": "Which format?", "blocking": True}]
        plan = make_plan(data=draft(questions=questions))
        assert plan.has_blocking_questions
        with pytest.raises(InvalidPlanTransitionError, match="questions"):
            plan.with_status(PlanStatus.APPROVED, NOW)
        assert plan.with_status(PlanStatus.REJECTED, NOW).status is PlanStatus.REJECTED

    def test_other_questions_allow_approval(self) -> None:
        plan = make_plan(data=draft(questions=[{"text": "Nice to have?", "blocking": False}]))
        assert plan.with_status(PlanStatus.APPROVED, NOW).status is PlanStatus.APPROVED

    def test_plan_is_unchanged_by_a_transition(self) -> None:
        plan = make_plan()
        plan.with_status(PlanStatus.APPROVED, NOW)
        assert plan.status is PlanStatus.DRAFT

    def test_workspace_must_be_absolute(self) -> None:
        with pytest.raises(ValidationError):
            make_plan(workspace=Path("relative"))

    def test_overall_risk(self) -> None:
        plan = make_plan()
        risks = (
            StepRisk(step="s1", level=RiskLevel.LOW, reasons=("x",)),
            StepRisk(step="s2", level=RiskLevel.HIGH, reasons=("y",)),
        )
        assert plan.model_copy(update={"risks": risks}).risk is RiskLevel.HIGH


class TestStepStatus:
    @pytest.mark.parametrize(("current", "new"), list(product(StepStatus, StepStatus)))
    def test_every_transition(self, current: StepStatus, new: StepStatus) -> None:
        if new in STEP_TRANSITIONS[current]:
            assert check_step_transition(current, new) is new
        else:
            with pytest.raises(InvalidPlanTransitionError):
                check_step_transition(current, new)

    def test_the_table(self) -> None:
        t = StepStatus
        assert {s: set(n) for s, n in STEP_TRANSITIONS.items()} == {
            t.PENDING: {t.READY, t.BLOCKED, t.SKIPPED, t.CANCELLED},
            t.READY: {t.RUNNING, t.BLOCKED, t.SKIPPED, t.CANCELLED},
            t.RUNNING: {t.VERIFYING, t.FAILED, t.BLOCKED, t.CANCELLED},
            t.VERIFYING: {t.DONE, t.FAILED, t.BLOCKED, t.CANCELLED},  # blocked when undone
            t.FAILED: {t.READY, t.SKIPPED, t.CANCELLED},
            t.BLOCKED: {t.READY, t.SKIPPED, t.CANCELLED},
            t.DONE: set(),
            t.SKIPPED: set(),
            t.CANCELLED: set(),
        }

    def test_terminal_statuses(self) -> None:
        terminal = {status for status in StepStatus if status.is_terminal}
        assert terminal == {StepStatus.DONE, StepStatus.SKIPPED, StepStatus.CANCELLED}

    def test_done_only_after_verifying(self) -> None:
        reach_done = {s for s, nexts in STEP_TRANSITIONS.items() if StepStatus.DONE in nexts}
        assert reach_done == {StepStatus.VERIFYING}

    def test_every_status_can_be_reached_and_left(self) -> None:
        reached = {new for nexts in STEP_TRANSITIONS.values() for new in nexts}
        assert reached | {StepStatus.PENDING} == set(StepStatus)
        for status in StepStatus:
            assert status.is_terminal or StepStatus.CANCELLED in STEP_TRANSITIONS[status]


class TestCheck:
    def test_valid_plan(self) -> None:
        result = checked(draft())
        assert result.order == ("s1",)
        assert [risk.step for risk in result.risks] == ["s1"]
        assert result.warnings == ()

    def test_order_follows_dependencies_and_keeps_the_plan_order(self) -> None:
        steps = [
            step("tests", depends_on=["model"]),
            step("docs"),
            step("model"),
            step("api", depends_on=["model", "docs"]),
        ]
        assert checked(draft(steps=steps)).order == ("docs", "model", "tests", "api")

    def test_same_answer_every_time(self) -> None:
        data = draft(steps=[step("b", depends_on=["a"]), step("a"), step("c", depends_on=["a"])])
        assert len({checked(data) for _ in range(5)}) == 1
        bad = draft(steps=[step("b", depends_on=["x"]), step("b", satisfies=["y"])])
        assert len({tuple(problems(bad)) for _ in range(5)}) == 1

    def test_cycle(self) -> None:
        steps = [
            step("a", depends_on=["c"]),
            step("b", depends_on=["a"]),
            step("c", depends_on=["b"]),
        ]
        assert problems(draft(steps=steps)) == [
            "steps: these depend on each other in a circle: a, b, c"
        ]

    def test_cycle_with_steps_outside_it(self) -> None:
        steps = [step("free"), step("a", depends_on=["b"]), step("b", depends_on=["a"])]
        assert problems(draft(steps=steps)) == [
            "steps: these depend on each other in a circle: a, b"
        ]

    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            (draft(steps=[step("a", depends_on=["a"])]), "step a: depends on itself"),
            (
                draft(steps=[step("a", depends_on=["ghost"])]),
                "step a: depends on 'ghost', not a step",
            ),
            (
                draft(steps=[step("a", satisfies=["ghost"])]),
                "step a: satisfies 'ghost', not a criterion",
            ),
            (
                draft(criteria=[{"id": "c1", "text": "t", "covers": ["ghost"]}]),
                "criterion c1: covers 'ghost', not a requirement",
            ),
            (
                draft(
                    requirements=[
                        {"id": "r1", "text": "t", "source": "stated"},
                        {"id": "r2", "text": "t", "source": "inferred"},
                    ]
                ),
                "requirement r2: no criterion shows it is met",
            ),
            (
                draft(
                    criteria=[
                        {"id": "c1", "text": "t", "covers": ["r1"]},
                        {"id": "c2", "text": "t", "covers": ["r1"]},
                    ]
                ),
                "criterion c2: no step meets it",
            ),
            (
                draft(steps=[step("r1")]),
                "steps: 'r1' is used more than once (also in requirements)",
            ),
            (
                draft(steps=[step("a"), step("a")]),
                "steps: 'a' is used more than once (also in steps)",
            ),
        ],
    )
    def test_links(self, data: dict[str, Any], expected: str) -> None:
        assert expected in problems(data)

    def test_all_problems_are_reported_at_once(self) -> None:
        steps = [step("a", depends_on=["ghost"], satisfies=["nope"])]
        assert len(problems(draft(steps=steps))) == 3  # ghost, nope, and c1 unmet

    @pytest.mark.parametrize(
        ("change", "path", "expected"),
        [
            ("create", "src/app.py", "src/app.py already exists, so would be modified"),
            ("modify", "src/gone.py", "src/gone.py doesn't exist, so can't be modified"),
            ("delete", "src/gone.py", "src/gone.py doesn't exist, so can't be deleted"),
        ],
    )
    def test_files_against_the_project(self, change: str, path: str, expected: str) -> None:
        data = draft(steps=[step(files=[{"path": path, "change": change}])])
        assert problems(data) == [f"step s1: {expected}"]

    def test_missing_files_are_allowed_when_the_project_wasnt_seen_completely(self) -> None:
        data = draft(steps=[step(files=[{"path": "src/unseen.py", "change": "modify"}])])
        result = checked(data, facts(complete=False))
        assert any("too large" in warning for warning in result.warnings)

    def test_file_listed_twice_in_a_step(self) -> None:
        files = [{"path": "new.py", "change": "create"}, {"path": "new.py", "change": "create"}]
        assert problems(draft(steps=[step(files=files)])) == [
            "step s1: lists new.py more than once"
        ]

    def test_steps_without_files(self) -> None:
        assert checked(draft(steps=[step(files=[])])).order == ("s1",)

    def test_secrets_are_removed(self) -> None:
        key = "sk-or-v1-" + "a1b2c3d4e5f6" * 5
        data = draft(summary=f"use {key}", steps=[step(detail=f"set password: {key}")])
        text = checked(data).draft.model_dump_json()
        assert key not in text
        assert REMOVED in text

    def test_not_a_git_repository(self) -> None:
        warnings = checked(draft(), facts(git=False)).warnings
        assert any("isn't a Git repository" in warning for warning in warnings)

    def test_blocking_questions_are_warned_about(self) -> None:
        data = draft(questions=[{"text": "Which format?", "blocking": True}])
        assert any("answered" in warning for warning in checked(data).warnings)


class TestRisk:
    def assess(
        self, *files: tuple[str, str], risk: str = "low", repository: RepositoryFacts | None = None
    ) -> StepRisk:
        impacts = [{"path": path, "change": change} for path, change in files]
        known = repository or facts(*(path for path, change in files if change != "create"))
        return assess(PlanStepDraft.model_validate(step(files=impacts, risk=risk)), known)

    @pytest.mark.parametrize(
        ("files", "level"),
        [
            ((("tests/test_app.py", "create"),), RiskLevel.LOW),
            ((("tests/test_app.py", "modify"),), RiskLevel.LOW),
            ((("docs/guide.md", "modify"),), RiskLevel.LOW),
            ((("README.md", "modify"),), RiskLevel.LOW),
            ((("src/new.py", "create"),), RiskLevel.LOW),
            ((("src/app.py", "modify"),), RiskLevel.MEDIUM),
            ((("src/app.py", "delete"),), RiskLevel.HIGH),
            ((("pyproject.toml", "modify"),), RiskLevel.HIGH),
            ((("frontend/package.json", "modify"),), RiskLevel.HIGH),
            ((("requirements-dev.txt", "modify"),), RiskLevel.HIGH),
            ((("Dockerfile", "modify"),), RiskLevel.HIGH),
            ((("backend/Dockerfile.prod", "modify"),), RiskLevel.HIGH),
            ((("docker-compose.yml", "create"),), RiskLevel.HIGH),
            ((("Makefile", "modify"),), RiskLevel.HIGH),
            ((("infra/main.tf", "create"),), RiskLevel.HIGH),
            (((".github/workflows/ci.yml", "modify"),), RiskLevel.HIGH),
            ((("app/migrations/0002_add.py", "create"),), RiskLevel.HIGH),
            (((".env", "modify"),), RiskLevel.HIGH),
            ((("config/secrets.yaml", "modify"),), RiskLevel.HIGH),
            ((("config/production.json", "modify"),), RiskLevel.HIGH),
            ((("id_rsa", "modify"),), RiskLevel.HIGH),
        ],
    )
    def test_rules(self, files: tuple[tuple[str, str], ...], level: RiskLevel) -> None:
        assert self.assess(*files).level is level

    def test_secret_files_say_derrick_cant_change_them(self) -> None:
        reasons = self.assess((".env", "modify")).reasons
        assert any("can't change" in reason for reason in reasons)

    def test_uncommitted_changes(self) -> None:
        repository = facts("src/app.py", "src/b.py", dirty=("src/app.py",))
        risk = self.assess(("src/app.py", "modify"), repository=repository)
        assert risk.level is RiskLevel.HIGH
        assert "changes files you haven't committed: src/app.py" in risk.reasons

    def test_uncommitted_changes_outside_git_are_unknown(self) -> None:
        risk = self.assess(("src/app.py", "modify"), repository=facts(git=False))
        assert risk.level is RiskLevel.MEDIUM

    def test_many_files(self) -> None:
        files = [(f"tests/test_{i}.py", "create") for i in range(MANY_FILES + 1)]
        risk = self.assess(*files)
        assert risk.level is RiskLevel.HIGH
        assert f"changes {MANY_FILES + 1} files" in risk.reasons
        assert self.assess(*files[:MANY_FILES]).level is RiskLevel.LOW

    @pytest.mark.parametrize("model", ["medium", "high"])
    def test_model_can_raise_the_risk(self, model: str) -> None:
        risk = self.assess(("tests/test_app.py", "create"), risk=model)
        assert risk.level is RiskLevel(model)
        assert risk.reasons == (f"estimated {model}: small",)

    def test_model_can_never_lower_it(self) -> None:
        risk = self.assess(("src/app.py", "delete"), risk="low")
        assert risk.level is RiskLevel.HIGH
        assert risk.reasons == ("deletes files",)

    def test_every_reason_is_given(self) -> None:
        repository = facts("pyproject.toml", "src/app.py", dirty=("pyproject.toml",))
        risk = self.assess(
            ("pyproject.toml", "modify"), ("src/app.py", "delete"), repository=repository
        )
        assert risk.reasons == (
            "deletes files",
            "changes what is installed, built, deployed or migrated",
            "changes files you haven't committed: pyproject.toml",
            "changes existing code",
        )

    def test_a_low_step_still_has_a_reason(self) -> None:
        assert self.assess(("tests/test_app.py", "create")).reasons == ("estimated low: small",)


class TestExpiry:
    def test_a_draft_expires_after_seven_days(self) -> None:
        plan = make_plan()
        assert timedelta(days=7) == DRAFT_LIFETIME
        assert expires_at(plan) == NOW + timedelta(days=7)
        assert not is_expired(plan, NOW)
        assert not is_expired(plan, NOW + DRAFT_LIFETIME - timedelta(microseconds=1))
        assert is_expired(plan, NOW + DRAFT_LIFETIME)
        assert is_expired(plan, NOW + timedelta(days=365))

    def test_time_zones_are_compared_correctly(self) -> None:
        plan = make_plan()
        india = timezone(timedelta(hours=5, minutes=30))
        deadline = (NOW + DRAFT_LIFETIME).astimezone(india)
        assert is_expired(plan, deadline)
        assert not is_expired(plan, deadline - timedelta(seconds=1))

    @pytest.mark.parametrize("status", [s for s in PlanStatus if s is not PlanStatus.DRAFT])
    def test_only_drafts_expire(self, status: PlanStatus) -> None:
        plan = make_plan(status)
        assert expires_at(plan) is None
        assert not is_expired(plan, NOW + timedelta(days=365))

    def test_now_must_include_a_time_zone(self) -> None:
        with pytest.raises(ValueError, match="time zone"):
            is_expired(make_plan(), datetime(2026, 12, 20))

    def test_an_expired_draft_can_be_marked_expired(self) -> None:
        plan = make_plan()
        later = NOW + DRAFT_LIFETIME
        assert is_expired(plan, later)
        assert plan.with_status(PlanStatus.EXPIRED, later).status is PlanStatus.EXPIRED
