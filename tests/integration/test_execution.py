"""Tool calls, from the model's request to the result."""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from derrick_engine.config import Config
from derrick_engine.contracts import (
    AgentTask,
    ExecutionResult,
    ExecutionStatus,
    FinishReason,
    ModelCapabilities,
    ModelRef,
    ModelRequest,
    ModelResponse,
    ModelResponseCompleted,
    ModelStreamItem,
    Permission,
    PermissionDecision,
    PermissionRequested,
    ResolvePermission,
    StartTask,
    TaskCompleted,
    TaskFailed,
    TaskOrigin,
    ToolCall,
    ToolExecutionFinished,
)
from derrick_engine.execution import ExecutionManager, create_tools
from derrick_engine.permissions import PermissionManager
from derrick_engine.providers import ModelRouter
from derrick_engine.runtime import AgentRuntime
from derrick_engine.sandbox import REMOVED, Sandbox
from derrick_engine.storage import AuditDecision, AuditLog, Database
from derrick_engine.tools import Tool, ToolContext, ToolError, ToolOutput
from derrick_engine.tools.base import Arguments

pytestmark = pytest.mark.anyio

ONCE = PermissionDecision.ALLOW_ONCE
DENY = PermissionDecision.DENY
S = ExecutionStatus


class NoArguments(Arguments):
    pass


class FakeTool(Tool[NoArguments]):
    name = "fake"
    description = "d"
    permissions = frozenset({Permission.PROCESS_EXECUTE})
    arguments_type = NoArguments
    timeout_seconds = 0.1

    def __init__(self, action: Callable[[], Any]) -> None:
        self.action = action

    async def run(self, arguments: NoArguments, context: ToolContext) -> ToolOutput:
        outcome = self.action()
        if asyncio.iscoroutine(outcome):
            outcome = await outcome
        return ToolOutput(str(outcome))


def fail(error: Exception) -> None:
    raise error


class Context:
    """Stands in for the runtime."""

    def __init__(self, task: AgentTask, answer: PermissionDecision) -> None:
        self.task = task
        self.answer = answer
        self.log: list[str] = []

    def started(self) -> None:
        self.log.append("started")

    def progress(self, output: str) -> None:
        self.log.append(output)

    async def request_permission(self, permissions: frozenset[Permission]) -> PermissionDecision:
        self.log.append("asked")
        return self.answer


class Harness:
    def __init__(self, database: Database, workspace: Path, sandbox: Sandbox | None) -> None:
        self.audit = AuditLog(database)
        self.registry = create_tools(sandbox)
        self.manager = ExecutionManager(
            registry=self.registry,
            permissions=PermissionManager(Config().permissions),
            audit=self.audit,
        )
        self.workspace = workspace
        self.context = self.new_context()

    def new_context(self, answer: PermissionDecision = ONCE, **fields: Any) -> Context:
        defaults = {
            "session_id": "s",
            "prompt": "x",
            "model": ModelRef(provider="p", model="m"),
            "origin": TaskOrigin.CLI,
            "workspace": self.workspace,
        }
        return Context(AgentTask.model_validate(defaults | fields), answer)

    async def call(
        self, name: str, arguments: dict[str, Any] | str | None = None, **options: Any
    ) -> ExecutionResult:
        if options:
            self.context = self.new_context(**options)
        raw = arguments if isinstance(arguments, str) else json.dumps(arguments or {})
        call = ToolCall(id="c", name=name, arguments_json=raw)
        return await self.manager.execute(call, self.context)

    async def audited(self) -> list[tuple[Any, ...]]:
        entries = await self.audit.entries(self.context.task.id)
        return [(e.tool, e.decision, e.decided_by, e.status) for e in entries]


@pytest.fixture
async def database(anyio_backend: str, tmp_path: Path) -> AsyncGenerator[Database, None]:
    async with await Database.open(tmp_path / "audit.db") as database:
        yield database


@pytest.fixture
def harness(database: Database, tmp_path: Path) -> Harness:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return Harness(database, workspace, None)


class TestOrder:
    async def test_reading_needs_no_answer(self, harness: Harness) -> None:
        (harness.workspace / "a").write_text("hello")
        result = await harness.call("read_file", {"path": "a"})
        assert (result.status, result.output) == (S.SUCCESS, "hello")
        assert harness.context.log == ["started"]
        assert await harness.audited() == [("read_file", "allowed", "rule", "success")]

    async def test_writing_asks_first(self, harness: Harness) -> None:
        result = await harness.call("write_file", {"path": "a", "content": "x"})
        assert result.status is S.SUCCESS
        assert harness.context.log == ["asked", "started"]
        assert await harness.audited() == [("write_file", "allowed", "user", "success")]

    async def test_refusal(self, harness: Harness) -> None:
        call = ("write_file", {"path": "a", "content": "x"})
        result = await harness.call(*call, answer=DENY)
        assert result.status is S.DENIED
        assert not (harness.workspace / "a").exists()
        await harness.call(*call)
        # Asked once, although the model tried twice. Both are recorded.
        assert harness.context.log == ["asked"]
        assert await harness.audited() == [
            ("write_file", "denied", "user", None),
            ("write_file", "denied", "earlier_answer", None),
        ]

    async def test_refused_call_is_recognized_however_it_is_written(self, harness: Harness) -> None:
        await harness.call("write_file", '{"path": "a", "content": "x"}', answer=DENY)
        await harness.call("write_file", '{"content":"x","path":"a"}')
        assert harness.context.log == ["asked"]

    async def test_does_not_run_if_it_cannot_be_recorded(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(*_: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(harness.audit, "record_decision", broken)
        with pytest.raises(OSError, match="disk full"):
            await harness.call("write_file", {"path": "a", "content": "x"})
        assert not (harness.workspace / "a").exists()


class TestInvalidCalls:
    @pytest.mark.parametrize(
        ("name", "arguments", "error"),
        [
            (
                "nope",
                {},
                "no tool called 'nope'. Available: list_files, find_files, read_file,",
            ),
            ("read_file", "{oops", "not a valid JSON object"),
            ("read_file", {}, "path: Field required"),
            ("read_file", {"path": "a", "x": 1}, "x: Extra inputs"),
            ("read_file", {"path": "a", "start_line": 0}, "start_line"),
        ],
    )
    async def test_are_explained_and_recorded(
        self, harness: Harness, name: str, arguments: Any, error: str
    ) -> None:
        result = await harness.call(name, arguments)
        assert result.status is S.ERROR
        assert error in (result.error or "")
        assert harness.context.log == []
        assert await harness.audited() == [(name, AuditDecision.INVALID, "rule", None)]

    async def test_unusable_workspace(self, harness: Harness) -> None:
        result = await harness.call("list_files", workspace=Path("/etc"))
        assert "workspace cannot be used" in (result.error or "")


class TestSecrets:
    KEY = "ghp_" + "a1B2" * 9

    async def test_keys_are_removed_from_output(self, harness: Harness) -> None:
        (harness.workspace / "settings.py").write_text(f"KEY = '{self.KEY}'")
        result = await harness.call("read_file", {"path": "settings.py"})
        assert result.output == f"KEY = '{REMOVED}'"

    async def test_placeholder_does_not_replace_the_key(self, harness: Harness) -> None:
        path = harness.workspace / "settings.py"
        path.write_text(f"KEY = '{self.KEY}'")
        content = f"KEY = '{REMOVED}'\nX = 1"
        result = await harness.call("write_file", {"path": "settings.py", "content": content})
        assert result.status is S.ERROR
        assert self.KEY in path.read_text()

    async def test_secret_file(self, harness: Harness) -> None:
        (harness.workspace / ".env").write_text("PASSWORD=x")
        result = await harness.call("read_file", {"path": ".env"})
        assert result.status is S.ERROR
        assert "PASSWORD" not in result.model_dump_json()

    async def test_from_a_command(
        self, database: Database, tmp_path: Path, sandbox: Sandbox
    ) -> None:
        (tmp_path / "a.txt").write_text(self.KEY)
        harness = Harness(database, tmp_path, sandbox)
        result = await harness.call("run_command", {"command": "cat a.txt"})
        assert result.output == REMOVED
        assert self.KEY not in str(harness.context.log)


class TestOutcomes:
    async def use(self, harness: Harness, action: Callable[[], Any]) -> ExecutionResult:
        harness.registry.register(FakeTool(action))
        return await harness.call("fake")

    async def test_tool_error(self, harness: Harness) -> None:
        result = await self.use(harness, lambda: fail(ToolError("no luck")))
        assert (result.status, result.error) == (S.ERROR, "no luck")

    async def test_bug_does_not_reveal_details(self, harness: Harness) -> None:
        result = await self.use(harness, lambda: fail(ValueError("private")))
        assert (result.status, result.error) == (S.ERROR, "internal error: ValueError")

    async def test_timeout(self, harness: Harness) -> None:
        result = await self.use(harness, lambda: asyncio.sleep(60))
        assert (result.status, result.error) == (S.TIMED_OUT, "stopped after 0.1 seconds")
        assert (await harness.audited())[0][-1] == "timed_out"

    async def test_timeout_inside_a_tool_is_a_bug(self, harness: Harness) -> None:
        result = await self.use(harness, lambda: fail(TimeoutError()))
        assert result.status is S.ERROR

    async def test_cancellation_is_recorded(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(FakeTool, "timeout_seconds", 60)
        running = asyncio.Event()

        async def wait() -> None:
            running.set()
            await asyncio.sleep(60)

        task = asyncio.create_task(self.use(harness, wait))
        await asyncio.wait_for(running.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await harness.audited())[0][-1] == "cancelled"


class TestAvailability:
    def names(self, harness: Harness, **fields: Any) -> list[str]:
        return [d.name for d in harness.manager.definitions(harness.new_context(**fields).task)]

    async def test_no_sandbox_means_no_terminal(self, harness: Harness) -> None:
        assert self.names(harness) == [
            "list_files",
            "find_files",
            "read_file",
            "edit_file",
            "write_file",
            "inspect_repository",  # looks without Git when there is no sandbox
        ]
        result = await harness.call("run_command", {"command": "echo hi"})
        assert "no tool called" in (result.error or "")

    async def test_sandbox_adds_the_terminal(
        self, database: Database, tmp_path: Path, sandbox: Sandbox
    ) -> None:
        assert "run_command" in self.names(Harness(database, tmp_path, sandbox))

    @pytest.mark.parametrize(
        "fields", [{"workspace": None}, {"origin": TaskOrigin.BROWSER}], ids=["none", "browser"]
    )
    async def test_restricted_tasks(
        self, database: Database, tmp_path: Path, sandbox: Sandbox, fields: dict[str, Any]
    ) -> None:
        """Tools are hidden, and also refused if a model asks for them anyway."""
        harness = Harness(database, tmp_path, sandbox)
        assert self.names(harness, **fields) == []
        for name, arguments in (
            ("read_file", {"path": "audit.db"}),
            ("write_file", {"path": "x", "content": "x"}),
            ("find_files", {"pattern": "*"}),
            ("edit_file", {"path": "x", "old_text": "a", "new_text": "b"}),
            ("search_files", {"pattern": "x"}),
            ("git", {"action": "status"}),
            ("run_command", {"command": "echo x > x"}),
        ):
            result = await harness.call(name, arguments, **fields)
            assert result.status is S.DENIED
            assert harness.context.log == []
        assert not (tmp_path / "x").exists()


class TestTerminal:
    @pytest.fixture
    def terminal(self, database: Database, tmp_path: Path, sandbox: Sandbox) -> Harness:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        return Harness(database, workspace, sandbox)

    async def test_runs_with_permission(self, terminal: Harness) -> None:
        result = await terminal.call("run_command", {"command": "echo hi"})
        assert (result.status, result.output) == (S.SUCCESS, "hi\n")
        assert terminal.context.log == ["asked", "started", "hi\n"]

    async def test_failure_includes_output(self, terminal: Harness) -> None:
        result = await terminal.call("run_command", {"command": "echo hi; exit 2"})
        assert (result.status, result.output, result.error) == (S.ERROR, "hi\n", "exit code 2")

    async def test_timeout(self, terminal: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("derrick_engine.tools.RunCommand.timeout_seconds", 0.3)
        result = await terminal.call("run_command", {"command": "sleep 60"})
        assert result.status is S.TIMED_OUT


class ScriptedModel:
    name = "scripted"

    def __init__(self, *turns: ModelResponse) -> None:
        self.turns = list(turns)

    async def list_models(self) -> Sequence[str]:
        return ()

    async def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(tool_calling=True)

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelStreamItem, None]:
        yield ModelResponseCompleted(response=self.turns.pop(0))

    async def aclose(self) -> None: ...


async def test_everything_together(database: Database, tmp_path: Path, sandbox: Sandbox) -> None:
    """A task writes a program and runs it, asking each time."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def call(name: str, **arguments: str) -> ModelResponse:
        calls = (ToolCall(id="c", name=name, arguments_json=json.dumps(arguments)),)
        return ModelResponse(tool_calls=calls, finish_reason=FinishReason.TOOL_CALLS)

    model = ScriptedModel(
        call("write_file", path="a.py", content="print(6 * 7)"),
        call("run_command", command="python3 a.py"),
        ModelResponse(text="It printed 42", finish_reason=FinishReason.STOP),
    )
    manager = Harness(database, workspace, sandbox).manager
    results: list[ExecutionResult] = []
    asked = 0
    async with AgentRuntime(
        models=ModelRouter([model]), tools=manager, origin=TaskOrigin.CLI
    ) as runtime:
        with runtime.subscribe() as events:
            runtime.send(
                StartTask(
                    request_id="r",
                    session_id="s",
                    prompt="go",
                    model=ModelRef(provider="scripted", model="m"),
                    workspace=workspace,
                )
            )
            async with asyncio.timeout(20):
                async for event in events:
                    if isinstance(event, PermissionRequested):
                        asked += 1
                        runtime.send(
                            ResolvePermission(
                                task_id=event.task_id,
                                permission_request_id=event.permission_request_id,
                                decision=ONCE,
                            )
                        )
                    if isinstance(event, ToolExecutionFinished):
                        results.append(event.result)
                    if isinstance(event, TaskCompleted | TaskFailed):
                        break
    assert isinstance(event, TaskCompleted)
    assert asked == 2
    assert results[1].output == "42\n"
    recorded = await AuditLog(database).entries(event.task_id)
    assert [(e.tool, e.status) for e in recorded] == [
        ("write_file", "success"),
        ("run_command", "success"),
    ]
