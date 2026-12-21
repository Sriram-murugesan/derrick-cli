"""Planning tasks: permissions, instructions, the plan tools and the plan store."""

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from derrick_engine.config import Config, PermissionRule
from derrick_engine.contracts import (
    AgentTask,
    ModelRef,
    Permission,
    Plan,
    PlanDraft,
    PlanStatus,
    RiskLevel,
    StartTask,
    StepScope,
    TaskOrigin,
    TaskPurpose,
    ToolDefinition,
)
from derrick_engine.execution import create_tools
from derrick_engine.instructions import load_system_message
from derrick_engine.memory import MemoryStore
from derrick_engine.permissions import PermissionManager
from derrick_engine.planning import DRAFT_LIFETIME, check
from derrick_engine.plans import PlanError, PlanStore
from derrick_engine.repository import inspect, summarize
from derrick_engine.runtime import AgentRuntime, CommandError
from derrick_engine.sandbox import Sandbox, Workspace
from derrick_engine.storage import Database
from derrick_engine.tools import InspectRepository, SubmitPlan, ToolContext, ToolError
from derrick_engine.tools.planning import MAX_REJECTED, inline_references
from sqlalchemy import text

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
KEY = "sk-or-v1-" + "a1b2c3d4e5f6" * 5
ALLOW, ASK, DENY = PermissionRule.ALLOW, PermissionRule.ASK, PermissionRule.DENY
CHAT, PLAN = TaskPurpose.CHAT, TaskPurpose.PLAN


def make_task(purpose: TaskPurpose = PLAN, **fields: Any) -> AgentTask:
    defaults: dict[str, Any] = {
        "session_id": "s",
        "prompt": "x",
        "model": ModelRef(provider="p", model="m"),
        "origin": TaskOrigin.CLI,
        "workspace": Path("/w"),
        "purpose": purpose,
    }
    if purpose is TaskPurpose.EXECUTE:
        defaults["step"] = StepScope(plan_id="p", step_id="s1", files=frozenset({"app.py"}))
    return AgentTask.model_validate(defaults | fields)


def step(id: str = "s1", **fields: Any) -> dict[str, Any]:
    return {
        "id": id,
        "title": f"do {id}",
        "files": [{"path": "app.py", "change": "modify"}],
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


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def database(tmp_path: Path) -> AsyncGenerator[Database, None]:
    async with await Database.open(tmp_path / "d.db") as database:
        yield database


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("print('hi')\n")
    return root


def make_plan(workspace: Path, task_id: str = "t", **fields: Any) -> Plan:
    checked = check(
        PlanDraft.model_validate(fields.pop("data", draft())),
        cast(Any, Mock(files=frozenset({"app.py"}), complete=True, git=None, git_state="x")),
    )
    assert not isinstance(checked, tuple)
    return Plan(
        workspace=workspace,
        session_id=fields.pop("session_id", f"s-{task_id}"),  # one session for each task
        task_id=task_id,
        model=ModelRef(provider="p", model="m"),
        git=None,
        draft=checked.draft,
        order=checked.order,
        risks=checked.risks,
        created_at=fields.pop("created_at", NOW),
        **fields,
    )


def resolved(path: Path) -> str:
    return str(path.resolve())


# Permissions.

TOOLS = {
    tool.name: tool.definition
    for tool in create_tools(
        cast(Sandbox, object()), cast(MemoryStore, Mock()), cast(PlanStore, Mock())
    ).all
}
READING = ["list_files", "find_files", "read_file", "search_files", "git", "inspect_repository"]
CHANGING = ["edit_file", "write_file", "run_command", "remember"]


def everything(rule: PermissionRule) -> PermissionManager:
    return PermissionManager(dict.fromkeys(Permission, rule))


class TestPermissions:
    def test_every_tool_is_covered(self) -> None:
        assert sorted(TOOLS) == sorted([*READING, *CHANGING, "submit_plan"])

    @pytest.mark.parametrize("name", READING)
    @pytest.mark.parametrize("purpose", list(TaskPurpose))
    def test_reading_is_allowed_for_any_purpose(self, name: str, purpose: TaskPurpose) -> None:
        manager = PermissionManager(Config().permissions)
        assert manager.rule(make_task(purpose), TOOLS[name]) is ALLOW

    @pytest.mark.parametrize("name", CHANGING)
    @pytest.mark.parametrize("config", [ALLOW, ASK, DENY])
    def test_a_plan_task_can_never_change_anything(self, name: str, config: PermissionRule) -> None:
        assert everything(config).rule(make_task(PLAN), TOOLS[name]) is DENY

    @pytest.mark.parametrize("name", CHANGING)
    def test_chat_tasks_are_unchanged(self, name: str) -> None:
        assert PermissionManager(Config().permissions).rule(make_task(CHAT), TOOLS[name]) is ASK

    @pytest.mark.parametrize("config", [ALLOW, ASK, DENY])
    def test_only_a_plan_task_can_submit_a_plan(self, config: PermissionRule) -> None:
        assert everything(config).rule(make_task(CHAT), TOOLS["submit_plan"]) is DENY

    def test_submitting_needs_no_answer_by_default(self) -> None:
        manager = PermissionManager(Config().permissions)
        assert manager.rule(make_task(PLAN), TOOLS["submit_plan"]) is ALLOW

    def test_config_can_deny_submitting(self) -> None:
        rules = Config().permissions | {Permission.PLAN_PROPOSE: DENY}
        manager = PermissionManager(rules)
        assert manager.rule(make_task(PLAN), TOOLS["submit_plan"]) is DENY

    @pytest.mark.parametrize("permission", list(Permission))
    @pytest.mark.parametrize("purpose", list(TaskPurpose))
    def test_every_permission(self, permission: Permission, purpose: TaskPurpose) -> None:
        definition = ToolDefinition(
            name="t",
            description="d",
            input_schema={"type": "object"},
            permissions=frozenset({permission}),
        )
        # What each purpose may never use, even when the config allows everything.
        never = {
            PLAN: set(Permission)
            - {
                Permission.FILESYSTEM_READ,
                Permission.FILESYSTEM_SENSITIVE,
                Permission.PLAN_PROPOSE,
            },
            CHAT: {Permission.PLAN_PROPOSE, Permission.PLAN_REPORT, Permission.PLAN_OUT_OF_SCOPE},
            TaskPurpose.EXECUTE: {
                Permission.PLAN_PROPOSE,
                Permission.MEMORY_WRITE,
                Permission.FILESYSTEM_IRREVERSIBLE,
                Permission.PLAN_OUT_OF_SCOPE,
            },
        }
        assert set(never) == set(TaskPurpose)
        rule = everything(ALLOW).rule(make_task(purpose), definition)
        assert (rule is DENY) is (permission in never[purpose])

    def test_reading_secrets_is_still_asked_about_in_a_plan(self) -> None:
        definition = TOOLS["read_file"].model_copy(
            update={
                "permissions": frozenset(
                    {Permission.FILESYSTEM_READ, Permission.FILESYSTEM_SENSITIVE}
                )
            }
        )
        manager = PermissionManager(Config().permissions)
        assert manager.rule(make_task(PLAN), definition) is ASK

    @pytest.mark.parametrize("purpose", list(TaskPurpose))
    def test_no_workspace_means_no_plan(self, purpose: TaskPurpose) -> None:
        task = make_task(purpose, workspace=None)
        assert everything(ALLOW).rule(task, TOOLS["submit_plan"]) is DENY
        browser = make_task(purpose, workspace=None, origin=TaskOrigin.BROWSER)
        assert everything(ALLOW).rule(browser, TOOLS["submit_plan"]) is DENY

    def test_default_config_says_so(self) -> None:
        assert Config().permissions[Permission.PLAN_PROPOSE] is ALLOW


class TestInstructions:
    def test_only_plan_tasks_get_planning_instructions(self, tmp_path: Path) -> None:
        chat = load_system_message(user_directory=tmp_path).content
        plan = load_system_message(user_directory=tmp_path, purpose=PLAN).content
        assert "# Planning" not in chat
        assert "# Planning" in plan
        assert plan.startswith(chat.split("\n\n")[0])
        assert "submit_plan" in plan and "inspect_repository" in plan

    def test_planning_comes_before_the_users_instructions(self, tmp_path: Path) -> None:
        (tmp_path / "instructions.md").write_text("Be brief.")
        plan = load_system_message(user_directory=tmp_path, purpose=PLAN).content
        assert plan.index("# Planning") < plan.index("Be brief.")


class TestRuntime:
    async def test_a_plan_needs_a_workspace(self) -> None:
        runtime = AgentRuntime(models=Mock(), tools=Mock(), origin=TaskOrigin.CLI)
        command = StartTask(
            request_id="r",
            session_id="s",
            prompt="plan it",
            model=ModelRef(provider="p", model="m"),
            purpose=PLAN,
        )
        with pytest.raises(CommandError, match="needs a workspace"):
            runtime.send(command)
        await runtime.aclose()

    def test_purpose_defaults_to_chat(self) -> None:
        command = StartTask(
            request_id="r", session_id="s", prompt="x", model=ModelRef(provider="p", model="m")
        )
        assert command.purpose is CHAT
        assert command.schema_version == 1


class TestSchema:
    def test_submit_plan_schema_has_no_references(self) -> None:
        schema: dict[str, Any] = dict(TOOLS["submit_plan"].input_schema)
        assert "$ref" not in json.dumps(schema)
        assert "$defs" not in json.dumps(schema)
        assert set(schema["required"]) == {"goal", "requirements", "criteria", "steps"}
        assert schema["additionalProperties"] is False

    def test_inlining_keeps_everything_else(self) -> None:
        schema = PlanDraft.model_json_schema()
        inlined = inline_references(schema)
        steps = inlined["properties"]["steps"]["items"]
        assert steps["properties"]["risk"]["enum"] == ["low", "medium", "high"]

    def test_self_reference_is_refused(self) -> None:
        schema = {"$defs": {"A": {"properties": {"a": {"$ref": "#/$defs/A"}}}}, "$ref": "#/$defs/A"}
        with pytest.raises(ValueError, match="refers to itself"):
            inline_references(schema)


# The plan store.


class TestStore:
    async def test_save_and_find(self, database: Database, workspace: Path) -> None:
        store = PlanStore(database, Clock())
        saved = await store.save(make_plan(workspace))
        assert saved.version == 1 and saved.supersedes is None
        assert await store.get(saved.id) == saved
        assert await store.latest_for_task("t") == saved
        assert await store.latest_for_task("other") is None
        assert list(await store.for_workspace(workspace)) == [saved]

    async def test_a_new_draft_replaces_the_tasks_last(
        self, database: Database, workspace: Path
    ) -> None:
        store = PlanStore(database, Clock())
        first = await store.save(make_plan(workspace))
        other = await store.save(make_plan(workspace, task_id="other"))
        second = await store.save(make_plan(workspace, created_at=NOW + timedelta(seconds=1)))
        assert (second.version, second.supersedes) == (2, first.id)
        assert (await store.get(first.id)).status is PlanStatus.SUPERSEDED
        assert (await store.get(other.id)).status is PlanStatus.DRAFT  # another session's
        assert await store.latest_for_task("t") == second

    async def test_a_revision_replaces_the_sessions_draft(
        self, database: Database, workspace: Path
    ) -> None:
        """Revising is a later task in the same session. Each version is kept."""
        store = PlanStore(database, Clock())
        first = await store.save(make_plan(workspace, session_id="s"))
        second = await store.save(
            make_plan(workspace, task_id="t2", session_id="s", created_at=NOW + timedelta(1))
        )
        third = await store.save(
            make_plan(workspace, task_id="t3", session_id="s", created_at=NOW + timedelta(2))
        )
        assert [(plan.version, plan.supersedes) for plan in (first, second, third)] == [
            (1, None),
            (2, first.id),
            (3, second.id),
        ]
        statuses = [plan.status for plan in await store.for_workspace(workspace)]
        assert statuses == [PlanStatus.DRAFT, PlanStatus.SUPERSEDED, PlanStatus.SUPERSEDED]

    async def test_a_failed_revision_keeps_the_draft(
        self, database: Database, workspace: Path
    ) -> None:
        store = PlanStore(database, Clock())
        first = await store.save(make_plan(workspace, session_id="s"))
        clash = make_plan(workspace, task_id="t2", session_id="s").model_copy(
            update={"id": first.id}
        )
        with pytest.raises(PlanError, match="couldn't be saved"):
            await store.save(clash)
        assert (await store.get(first.id)).status is PlanStatus.DRAFT

    async def test_finding_by_the_start_of_an_id(self, database: Database, workspace: Path) -> None:
        store = PlanStore(database, Clock())
        one = await store.save(make_plan(workspace).model_copy(update={"id": "ab12"}))
        await store.save(make_plan(workspace, task_id="u").model_copy(update={"id": "ab34"}))
        assert await store.find("ab12") == one
        assert await store.find("ab1") == one
        with pytest.raises(PlanError, match="more than one plan starts with 'ab'"):
            await store.find("ab")
        with pytest.raises(PlanError, match="there is no plan 'cd'"):
            await store.find("cd")
        with pytest.raises(PlanError, match="no plan '%'"):
            await store.find("%")  # not a wildcard
        with pytest.raises(PlanError, match="say which plan"):
            await store.find("")

    async def test_warnings_are_kept(self, database: Database, workspace: Path) -> None:
        store = PlanStore(database, Clock())
        saved = await store.save(make_plan(workspace, warnings=("Git couldn't be used.",)))
        assert (await store.find(saved.id)).warnings == ("Git couldn't be used.",)

    async def test_plans_kept_before_warnings_still_load(
        self, database: Database, workspace: Path
    ) -> None:
        saved = await PlanStore(database, Clock()).save(make_plan(workspace))
        document = saved.model_dump(mode="json")
        del document["warnings"]
        assert Plan.model_validate(document).warnings == ()

    async def test_only_drafts_are_saved(self, database: Database, workspace: Path) -> None:
        store = PlanStore(database, Clock())
        with pytest.raises(PlanError):
            await store.save(make_plan(workspace, status=PlanStatus.APPROVED))

    async def test_failed_save_keeps_the_earlier_draft(
        self, database: Database, workspace: Path
    ) -> None:
        store = PlanStore(database, Clock())
        first = await store.save(make_plan(workspace))
        clash = make_plan(workspace).model_copy(update={"id": first.id})  # can't be inserted
        with pytest.raises(PlanError, match="couldn't be saved"):
            await store.save(clash)
        assert (await store.get(first.id)).status is PlanStatus.DRAFT
        assert len(await store.for_workspace(workspace)) == 1

    async def test_expiry_is_exact_and_kept(self, database: Database, workspace: Path) -> None:
        clock = Clock()
        store = PlanStore(database, clock)
        saved = await store.save(make_plan(workspace))
        clock.now = NOW + DRAFT_LIFETIME - timedelta(microseconds=1)
        assert (await store.get(saved.id)).status is PlanStatus.DRAFT
        clock.now = NOW + DRAFT_LIFETIME
        expired = await store.get(saved.id)
        assert expired.status is PlanStatus.EXPIRED
        assert [plan.id for plan in await store.for_workspace(workspace)] == [saved.id]
        async with database.engine.connect() as connection:
            status = (await connection.execute(text("SELECT status FROM plans"))).scalar()
        assert status == "expired"  # saved, not only shown

    async def test_approving_and_rejecting(self, database: Database, workspace: Path) -> None:
        clock = Clock()
        store = PlanStore(database, clock)
        first = await store.save(make_plan(workspace, task_id="a"))
        second = await store.save(make_plan(workspace, task_id="b"))
        clock.now = NOW + timedelta(hours=1)
        approved = await store.decide(first.id, PlanStatus.APPROVED)
        assert (approved.status, approved.decided_at) == (PlanStatus.APPROVED, clock.now)
        assert (await store.decide(second.id, PlanStatus.REJECTED)).status is PlanStatus.REJECTED
        with pytest.raises(PlanError, match="approved"):
            await store.decide(first.id, PlanStatus.REJECTED)

    @pytest.mark.parametrize(
        "status", [s for s in PlanStatus if s not in (PlanStatus.APPROVED, PlanStatus.REJECTED)]
    )
    async def test_only_approve_or_reject(
        self, database: Database, workspace: Path, status: PlanStatus
    ) -> None:
        store = PlanStore(database, Clock())
        saved = await store.save(make_plan(workspace))
        with pytest.raises(PlanError, match="only be approved or rejected"):
            await store.decide(saved.id, status)

    async def test_blocking_questions_stop_approval(
        self, database: Database, workspace: Path
    ) -> None:
        store = PlanStore(database, Clock())
        data = draft(questions=[{"text": "Which format?", "blocking": True}])
        saved = await store.save(make_plan(workspace, data=data))
        with pytest.raises(PlanError, match="questions"):
            await store.decide(saved.id, PlanStatus.APPROVED)
        assert (await store.get(saved.id)).status is PlanStatus.DRAFT

    async def test_expired_or_replaced_drafts_cant_be_approved(
        self, database: Database, workspace: Path
    ) -> None:
        clock = Clock()
        store = PlanStore(database, clock)
        old = await store.save(make_plan(workspace))
        await store.save(make_plan(workspace))
        with pytest.raises(PlanError, match="superseded"):
            await store.decide(old.id, PlanStatus.APPROVED)
        late = await store.save(make_plan(workspace, task_id="late"))
        clock.now = NOW + DRAFT_LIFETIME
        with pytest.raises(PlanError, match="expired"):
            await store.decide(late.id, PlanStatus.APPROVED)

    async def test_damaged_plans_are_left_out_but_kept(
        self, database: Database, workspace: Path
    ) -> None:
        store = PlanStore(database, Clock())
        saved = await store.save(make_plan(workspace))
        async with database.engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO plans VALUES ('bad', :w, 's', 't2', 'draft', :c, '{not json')"),
                {"w": resolved(workspace), "c": NOW.isoformat()},
            )
        assert [plan.id for plan in await store.for_workspace(workspace)] == [saved.id]
        with pytest.raises(PlanError, match="damaged"):
            await store.get("bad")
        async with database.engine.connect() as connection:
            count = (await connection.execute(text("SELECT count(*) FROM plans"))).scalar()
        assert count == 2

    async def test_a_plan_with_a_status_no_longer_used_is_left_out_but_kept(
        self, database: Database, workspace: Path
    ) -> None:
        # "failed" was never given to a plan, but if one had it, it mustn't stop the rest.
        store = PlanStore(database, Clock())
        saved = await store.save(make_plan(workspace))
        document = json.loads(saved.model_dump_json())
        document.update(id="old", status="failed")
        async with database.engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO plans VALUES ('old', :w, 's', 't2', 'failed', :c, :d)"),
                {"w": resolved(workspace), "c": NOW.isoformat(), "d": json.dumps(document)},
            )
        assert [plan.id for plan in await store.for_workspace(workspace)] == [saved.id]
        with pytest.raises(PlanError, match="damaged"):
            await store.get("old")
        async with database.engine.connect() as connection:
            count = (await connection.execute(text("SELECT count(*) FROM plans"))).scalar()
        assert count == 2

    async def test_two_processes_saving_at_once(self, tmp_path: Path, workspace: Path) -> None:
        path = tmp_path / "shared.db"
        async with await Database.open(path) as one, await Database.open(path) as two:
            first, second = PlanStore(one, Clock()), PlanStore(two, Clock())
            saved = await asyncio.gather(
                *(
                    store.save(make_plan(workspace, task_id=f"t{i}"))
                    for i in range(10)
                    for store in (first, second)
                )
            )
            assert len({plan.id for plan in saved}) == 20
            assert len(await first.for_workspace(workspace)) == 20

    async def test_a_plan_changed_meanwhile_is_not_overwritten(
        self, database: Database, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = PlanStore(database, Clock())
        saved = await store.save(make_plan(workspace))
        original = PlanStore._load

        async def stale(self: PlanStore, connection: Any, condition: Any) -> list[Plan]:
            plans = await original(self, connection, condition)
            # Another process rejects it after it was read.
            await connection.execute(text("UPDATE plans SET status = 'rejected'"))
            return plans

        monkeypatch.setattr(PlanStore, "_load", stale)
        with pytest.raises(PlanError, match="changed by something else"):
            await store.decide(saved.id, PlanStatus.APPROVED)
        monkeypatch.undo()
        async with database.engine.connect() as connection:
            status = (await connection.execute(text("SELECT status FROM plans"))).scalar()
        assert status == "draft"  # the whole decision was undone

    async def test_nothing_is_ever_deleted(self) -> None:
        source = Path(PlanStore.__module__.replace(".", "/") + ".py")
        code = (Path(__file__).parents[2] / "packages/engine/src" / source).read_text()
        assert "delete(" not in code and "DELETE" not in code


# The tools.


class Tools:
    def __init__(self, database: Database, workspace: Path, clock: Clock) -> None:
        self.store = PlanStore(database, clock)
        self.submit = SubmitPlan(None, self.store, clock)
        self.workspace = workspace

    def context(self, purpose: TaskPurpose = PLAN, task_id: str = "t") -> ToolContext:
        task = make_task(purpose, id=task_id, workspace=self.workspace)
        return ToolContext(Workspace(self.workspace), lambda text: None, task)

    async def run(self, data: dict[str, Any], **options: Any) -> str:
        arguments = SubmitPlan.arguments_type.model_validate(data)
        return (await self.submit.run(arguments, self.context(**options))).text


@pytest.fixture
def tools(database: Database, workspace: Path) -> Tools:
    return Tools(database, workspace, Clock())


class TestSubmitPlan:
    async def test_a_valid_plan_is_saved_as_a_draft(self, tools: Tools) -> None:
        text = await tools.run(draft())
        plan = await tools.store.latest_for_task("t")
        assert plan is not None
        assert plan.status is PlanStatus.DRAFT
        assert plan.workspace == tools.workspace.resolve()
        assert plan.model == ModelRef(provider="p", model="m")
        assert f"Saved plan {plan.id} (version 1)" in text
        assert "It expires on 2026-12-21" in text
        assert "isn't a Git repository" in text
        assert len(plan.warnings) == 1  # kept, to show the user too
        assert "isn't a Git repository" in plan.warnings[0]

    async def test_problems_are_reported_and_nothing_is_saved(self, tools: Tools) -> None:
        bad = draft(steps=[step(files=[{"path": "missing.py", "change": "modify"}])])
        with pytest.raises(ToolError) as caught:
            await tools.run(bad)
        assert "missing.py doesn't exist" in str(caught.value)
        assert f"({MAX_REJECTED - 1} more tries)" in str(caught.value)
        assert await tools.store.latest_for_task("t") is None

    async def test_three_tries_at_most(self, tools: Tools) -> None:
        bad = draft(steps=[step(depends_on=["ghost"])])
        said = []
        for _ in range(MAX_REJECTED):
            with pytest.raises(ToolError) as caught:
                await tools.run(bad)
            said.append(str(caught.value))
        assert "(2 more tries)" in said[0]
        assert "(1 more try)" in said[1]
        assert "That was the last try" in str(caught.value)
        with pytest.raises(ToolError, match="no more are accepted"):
            await tools.run(draft())  # even a valid one
        assert await tools.store.latest_for_task("t") is None
        await tools.run(draft(), task_id="another")  # other tasks are unaffected

    async def test_checked_against_a_fresh_look(self, tools: Tools) -> None:
        later = draft(steps=[step(files=[{"path": "later.py", "change": "modify"}])])
        with pytest.raises(ToolError):
            await tools.run(later)
        (tools.workspace / "later.py").write_text("")
        await tools.run(later)
        assert await tools.store.latest_for_task("t") is not None

    async def test_derrick_decides_the_risk(self, tools: Tools) -> None:
        data = draft(steps=[step(files=[{"path": "app.py", "change": "delete"}], risk="low")])
        text = await tools.run(data)
        plan = await tools.store.latest_for_task("t")
        assert plan is not None and plan.risk is RiskLevel.HIGH
        assert "Overall risk, worked out by Derrick: high" in text

    async def test_secrets_are_never_kept(self, tools: Tools) -> None:
        await tools.run(draft(summary=f"use {KEY}", steps=[step(detail=f"token: {KEY}")]))
        plan = await tools.store.latest_for_task("t")
        assert plan is not None and KEY not in plan.model_dump_json()

    async def test_blocking_questions_are_pointed_out(self, tools: Tools) -> None:
        text = await tools.run(draft(questions=[{"text": "CSV or TSV?", "blocking": True}]))
        assert "can't be approved until its blocking questions are answered" in text

    async def test_only_plan_tasks(self, tools: Tools) -> None:
        with pytest.raises(ToolError, match="only a planning task"):
            await tools.run(draft(), purpose=CHAT)

    async def test_saving_failing_is_reported(
        self, tools: Tools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(plan: Plan) -> Plan:
            raise PlanError("the plan couldn't be saved: OperationalError")

        monkeypatch.setattr(tools.store, "save", broken)
        with pytest.raises(ToolError, match="couldn't be saved"):
            await tools.run(draft())

    async def test_cancelled_while_looking_saves_nothing(
        self, tools: Tools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started = asyncio.Event()

        async def slow(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await asyncio.sleep(60)

        monkeypatch.setattr("derrick_engine.tools.planning.inspect", slow)
        job = asyncio.create_task(tools.run(draft()))
        await started.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert await tools.store.latest_for_task("t") is None

    async def test_cancelled_while_saving_keeps_a_whole_plan(
        self, tools: Tools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = tools.store.save
        started = asyncio.Event()

        async def slow_save(plan: Plan) -> Plan:
            started.set()
            await asyncio.sleep(0.05)
            return await original(plan)

        monkeypatch.setattr(tools.store, "save", slow_save)
        job = asyncio.create_task(tools.run(draft()))
        await started.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        await asyncio.sleep(0.2)  # the save, once started, finishes
        plan = await tools.store.latest_for_task("t")
        assert plan is not None and plan.status is PlanStatus.DRAFT
        assert Plan.model_validate_json(plan.model_dump_json()) == plan


class TestInspectRepository:
    async def test_describes_the_project(self, workspace: Path) -> None:
        tool = InspectRepository(None)
        context = ToolContext(Workspace(workspace), lambda text: None)
        text = (await tool.run(InspectRepository.arguments_type(), context)).text
        assert text == summarize(await inspect(Workspace(workspace), None))

    async def test_needs_a_workspace(self) -> None:
        context = ToolContext(None, lambda text: None)
        with pytest.raises(ToolError):
            await InspectRepository(None).run(InspectRepository.arguments_type(), context)
