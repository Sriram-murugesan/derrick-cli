"""Checkpoints, and undoing."""

import asyncio
import json
import os
import sqlite3
import stat
import time
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import pytest
from derrick_engine.checkpoints import Checkpoints, Keep
from derrick_engine.checkpoints.readers import Identify
from derrick_engine.config import CheckpointSettings, Config
from derrick_engine.contracts import (
    AgentTask,
    ExecutionResult,
    ExecutionStatus,
    ModelRef,
    Permission,
    PermissionDecision,
    TaskOrigin,
    ToolCall,
)
from derrick_engine.execution import (
    ExecutionManager,
    Undo,
    UndoAction,
    UndoError,
    UndoPlan,
    UndoResult,
    create_tools,
)
from derrick_engine.permissions import PermissionManager
from derrick_engine.sandbox import Sandbox
from derrick_engine.storage import AuditLog, Database

pytestmark = pytest.mark.anyio

S = ExecutionStatus
RESTORE, BRING_BACK, REMOVE = UndoAction.RESTORE, UndoAction.BRING_BACK, UndoAction.REMOVE


class Context:
    def __init__(self, task: AgentTask, answer: PermissionDecision) -> None:
        self.task = task
        self.answer = answer
        self.asked: list[frozenset[Permission]] = []
        self.on_start: Callable[[], object] = lambda: None

    def started(self) -> None:
        self.on_start()

    def progress(self, output: str) -> None: ...

    async def request_permission(self, permissions: frozenset[Permission]) -> PermissionDecision:
        self.asked.append(permissions)
        return self.answer


class Derrick:
    """Everything but the model and the interface."""

    def __init__(
        self,
        database: Database,
        workspace: Path,
        sandbox: Sandbox | None,
        *,
        origin: TaskOrigin = TaskOrigin.CLI,
        limits: CheckpointSettings | None = None,
        share_sensitive: bool = False,
        keep: Keep | None = None,
        **rules: str,
    ) -> None:
        names = {name.replace("_", "."): rule for name, rule in rules.items()}
        config = Config.model_validate({"permissions": names})
        permissions = PermissionManager(config.permissions)
        self.workspace = workspace
        self.audit = AuditLog(database)
        self.checkpoints = Checkpoints(
            database, limits or config.checkpoints, share_sensitive=share_sensitive, keep=keep
        )
        self.manager = ExecutionManager(
            registry=create_tools(sandbox),
            permissions=permissions,
            audit=self.audit,
            checkpoints=self.checkpoints,
        )
        self.undo = Undo(
            checkpoints=self.checkpoints,
            permissions=permissions,
            audit=self.audit,
            origin=origin,
        )
        self.task = AgentTask(
            session_id="the-session",
            prompt="x",
            model=ModelRef(provider="p", model="m"),
            origin=TaskOrigin.CLI,
            workspace=workspace,
        )
        self.context = Context(self.task, PermissionDecision.ALLOW_ONCE)

    async def call(self, name: str, **arguments: Any) -> ExecutionResult:
        call = ToolCall(id="c", name=name, arguments_json=json.dumps(arguments))
        return await self.manager.execute(call, self.context)

    async def write(self, path: str, content: str) -> None:
        result = await self.call("write_file", path=path, content=content)
        assert result.status is S.SUCCESS, result.error

    async def command(self, command: str) -> ExecutionResult:
        result = await self.call("run_command", command=command)
        assert result.status is S.SUCCESS, (result.error, result.output)
        return result

    async def preview(self) -> UndoPlan:
        plan = await self.undo.preview(self.workspace)
        assert plan is not None
        return plan

    async def undo_latest(self, *, overwrite: bool = False) -> UndoResult:
        return await self.undo.apply(await self.preview(), overwrite=overwrite)

    async def nothing_to_undo(self) -> bool:
        return await self.undo.preview(self.workspace) is None


def look(workspace: Path) -> dict[str, tuple[str, str]]:
    """Everything in a directory, so that two moments can be compared exactly."""
    found = {}
    for path in sorted(workspace.rglob("*")):
        mode = oct(stat.S_IMODE(path.lstat().st_mode))
        if path.is_symlink():
            content = f"-> {path.readlink()}"
        else:
            content = "/" if path.is_dir() else path.read_bytes().hex()
        found[str(path.relative_to(workspace))] = (mode, content)
    return found


def actions(plan: UndoPlan) -> dict[str, UndoAction]:
    return {file.path: file.action for file in plan.files}


@pytest.fixture
async def database(anyio_backend: str, private_home: Path) -> AsyncGenerator[Database, None]:
    async with await Database.open() as database:
        yield database


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def derrick(database: Database, workspace: Path) -> Derrick:
    """Without commands."""
    return Derrick(database, workspace, None)


@pytest.fixture
def terminal(database: Database, workspace: Path, sandbox: Sandbox) -> Derrick:
    """With commands."""
    return Derrick(database, workspace, sandbox)


class TestFiles:
    async def test_edited(self, derrick: Derrick) -> None:
        path = derrick.workspace / "a.py"
        path.write_bytes(b"one\r\ntwo\xc3\xa9\n")
        path.chmod(0o750)
        before = look(derrick.workspace)
        await derrick.call("edit_file", path="a.py", old_text="two", new_text="2")
        assert look(derrick.workspace) != before
        plan = await derrick.preview()
        assert (plan.tool, plan.subject, plan.session_id) == ("edit_file", "a.py", "the-session")
        assert actions(plan) == {"a.py": RESTORE}
        assert not plan.conflicts
        result = await derrick.undo.apply(plan, overwrite=False)
        assert (result.done, result.kept, result.failed) == (["a.py"], [], [])
        assert look(derrick.workspace) == before
        assert await derrick.nothing_to_undo()

    async def test_created(self, derrick: Derrick) -> None:
        await derrick.write("new.txt", "x")
        assert actions(await derrick.preview()) == {"new.txt": REMOVE}
        await derrick.undo_latest()
        assert look(derrick.workspace) == {}

    async def test_created_in_new_directories(self, derrick: Derrick) -> None:
        (derrick.workspace / "old").mkdir()
        before = look(derrick.workspace)
        await derrick.write("old/a/b/new.txt", "x")
        await derrick.undo_latest()
        assert look(derrick.workspace) == before

    async def test_directory_that_is_now_used_for_more(self, derrick: Derrick) -> None:
        await derrick.write("d/new.txt", "x")
        (derrick.workspace / "d/mine.txt").write_text("mine")
        result = await derrick.undo_latest()
        assert result.done == ["d/new.txt"]
        assert result.kept == [("d", "it has other files in it")]
        assert (derrick.workspace / "d/mine.txt").read_text() == "mine"
        assert await derrick.nothing_to_undo()

    async def test_several_operations_from_the_latest(self, derrick: Derrick) -> None:
        for text in ("1", "2", "3"):
            await derrick.write("a", text)
        for expected in ("2", "1"):
            await derrick.undo_latest()
            assert (derrick.workspace / "a").read_text() == expected
        await derrick.undo_latest()
        assert look(derrick.workspace) == {}
        assert await derrick.nothing_to_undo()

    async def test_failed_operation_is_not_listed(self, derrick: Derrick) -> None:
        (derrick.workspace / "a").write_text("x")
        result = await derrick.call("edit_file", path="a", old_text="nope", new_text="y")
        assert result.status is S.ERROR
        await derrick.call("read_file", path="a")
        await derrick.call("edit_file", path="missing", old_text="nope", new_text="y")
        assert await derrick.nothing_to_undo()

    async def test_through_a_link(self, derrick: Derrick) -> None:
        (derrick.workspace / "real").write_text("old")
        (derrick.workspace / "link").symlink_to("real")
        before = look(derrick.workspace)
        await derrick.write("link", "new")
        assert actions(await derrick.preview()) == {"real": RESTORE}
        await derrick.undo_latest()
        assert look(derrick.workspace) == before

    async def test_project_is_undone_only_in_itself(
        self, derrick: Derrick, database: Database, tmp_path: Path
    ) -> None:
        await derrick.write("a", "x")
        (tmp_path / "other").mkdir()
        assert await Derrick(database, tmp_path / "other", None).nothing_to_undo()

    async def test_not_made_until_allowed(self, derrick: Derrick) -> None:
        derrick.context.answer = PermissionDecision.DENY
        await derrick.call("write_file", path="a", content="x")
        with sqlite3.connect(os.environ["XDG_DATA_HOME"] + "/derrick/derrick.db") as db:
            assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == (0,)
        db.close()


class TestCommands:
    async def test_deleted(self, terminal: Derrick) -> None:
        (terminal.workspace / "d/deep").mkdir(parents=True)
        (terminal.workspace / "d/a.bin").write_bytes(bytes(range(256)))
        (terminal.workspace / "d/deep/b").write_text("b")
        (terminal.workspace / "d/deep/b").chmod(0o600)
        (terminal.workspace / "link").symlink_to("d/a.bin")
        (terminal.workspace / "empty").mkdir(mode=0o711)
        before = look(terminal.workspace)
        await terminal.command('rm -rf ./* && test -z "$(ls)"')
        assert look(terminal.workspace) == {}
        plan = await terminal.preview()
        assert set(actions(plan).values()) == {BRING_BACK}
        assert plan.subject.startswith("rm -rf")
        await terminal.undo_latest()
        assert look(terminal.workspace) == before

    @pytest.mark.parametrize(
        "command",
        [
            "python3 -c 'import os; os.unlink(\"a\")'",
            "printf 'un''link a' > s.sh; sh s.sh",
            "find . -name a -delete; echo hi > new",
            "true > a",
            "mv a b",
            "mv d e; echo x > d",
            "ln -sf /etc/passwd a",
            "chmod 0 a",
            "chmod 0 d",
            "unlink link; mkdir link; touch link/x",
            "mkdir x; mv a d x; ln -s x d",
            "cat a > t; mv t a; mkdir -p n/m; touch n/m/o; chmod 500 n",
            "touch -r a ref; printf X > a; touch -r ref a; unlink ref",
        ],
    )
    async def test_however_it_is_done(self, terminal: Derrick, command: str) -> None:
        (terminal.workspace / "a").write_text("a")
        (terminal.workspace / "d").mkdir()
        (terminal.workspace / "d/f").write_text("f")
        (terminal.workspace / "link").symlink_to("a")
        before = look(terminal.workspace)
        await terminal.command(command)
        result = await terminal.undo_latest()
        assert (result.kept, result.failed) == ([], [])
        assert look(terminal.workspace) == before
        assert await terminal.nothing_to_undo()

    async def test_what_could_not_be_seen_is_not_removed(self, terminal: Derrick) -> None:
        (terminal.workspace / "d").mkdir()
        (terminal.workspace / "d/f").write_text("f")
        await terminal.command("chmod 0 d; mv d e")
        result = await terminal.undo_latest()
        assert result.kept == [("e", "it has other files in it")]
        assert (terminal.workspace / "d/f").read_text() == "f"

    async def test_many_files_at_once(self, terminal: Derrick) -> None:
        for number in range(200):
            (terminal.workspace / f"{number}").write_text(str(number))
        before = look(terminal.workspace)
        await terminal.command("for i in 1 2 3; do rm ${i}*; done; echo x > 0; touch new")
        assert len(look(terminal.workspace)) < 200
        result = await terminal.undo_latest()
        assert not result.failed
        assert look(terminal.workspace) == before

    async def test_harmless_one_is_not_listed(self, terminal: Derrick) -> None:
        await terminal.write("a", "x")
        await terminal.command("cat a; touch a")
        assert (await terminal.preview()).tool == "write_file"

    async def test_one_that_only_filled_caches_is_passed_over(self, terminal: Derrick) -> None:
        # As when a fix is followed by running the tests: undo should reach the fix.
        (terminal.workspace / "src").mkdir()
        await terminal.write("src/a.py", "fixed")
        await terminal.command(
            "mkdir -p src/__pycache__ .pytest_cache/v/cache .mypy_cache .ruff_cache && "
            "touch src/__pycache__/a.pyc .pytest_cache/v/cache/lastfailed "
            ".mypy_cache/x .ruff_cache/x"
        )
        plan = await terminal.preview()
        assert (plan.tool, actions(plan)) == ("write_file", {"src/a.py": REMOVE})
        await terminal.undo.apply(plan, overwrite=False)
        assert not (terminal.workspace / "src/a.py").exists()
        assert (terminal.workspace / "src/__pycache__/a.pyc").exists()

    async def test_one_that_also_changed_other_files_is_not(self, terminal: Derrick) -> None:
        await terminal.write("a", "x")
        await terminal.command("mkdir __pycache__ && touch __pycache__/a.pyc && echo y > a")
        plan = await terminal.preview()
        assert plan.tool == "run_command"
        assert actions(plan) == {"__pycache__": REMOVE, "__pycache__/a.pyc": REMOVE, "a": RESTORE}

    async def test_failing_one_can_be_undone(self, terminal: Derrick) -> None:
        (terminal.workspace / "a").write_text("x")
        result = await terminal.call("run_command", command="rm a; exit 3")
        assert result.status is S.ERROR
        await terminal.undo_latest()
        assert (terminal.workspace / "a").read_text() == "x"

    async def test_timed_out_one_can_be_undone(
        self, terminal: Derrick, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("derrick_engine.tools.RunCommand.timeout_seconds", 1)
        (terminal.workspace / "a").write_text("x")
        result = await terminal.call("run_command", command="rm a; sleep 60")
        assert result.status is S.TIMED_OUT
        plan = await terminal.preview()
        assert not plan.conflicts
        await terminal.undo.apply(plan, overwrite=False)
        assert (terminal.workspace / "a").read_text() == "x"

    async def test_stopped_one_can_be_undone(self, terminal: Derrick) -> None:
        path = terminal.workspace / "a"
        path.write_text("x")
        call = asyncio.create_task(terminal.call("run_command", command="rm a; sleep 60"))
        async with asyncio.timeout(10):
            while path.exists():  # noqa: ASYNC110 - another program removes it
                await asyncio.sleep(0.02)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await terminal.undo_latest()
        assert path.read_text() == "x"

    async def test_secrets_are_neither_copied_nor_touched(
        self, terminal: Derrick, private_home: Path
    ) -> None:
        (terminal.workspace / "d/.ssh").mkdir(parents=True)
        (terminal.workspace / "d/.env").write_text("PASSWORD=hunter2")
        (terminal.workspace / "d/.ssh/config").write_text("hunter2 too")
        os.link(terminal.workspace / "d/.env", terminal.workspace / "ordinary")
        (terminal.workspace / "d/a").write_text("a")
        await terminal.command("mv d e; echo changed > e/a")
        plan = await terminal.preview()
        assert not any(".env" in path or ".ssh" in path for path in actions(plan))
        result = await terminal.undo.apply(plan, overwrite=False)
        assert (terminal.workspace / "d/a").read_text() == "a"
        # They were moved by the command, and undoing can't put them back, but says so.
        assert result.kept == [("e", "it has other files in it")]
        assert (terminal.workspace / "e/.env").read_text() == "PASSWORD=hunter2"
        saved = private_home / ".local/share/derrick"
        for path in saved.rglob("*"):
            assert path.is_dir() or b"hunter2" not in path.read_bytes()

    async def test_files_that_may_hold_secrets_are_not_copied(
        self, terminal: Derrick, private_home: Path
    ) -> None:
        """Commands see them as empty, so can't change them, so a copy isn't needed."""
        (terminal.workspace / "prod.yaml").write_text("password: hunter2-horse\n")
        (terminal.workspace / "a").write_text("a")
        await terminal.command("echo changed > a")
        await terminal.undo_latest()
        assert (terminal.workspace / "a").read_text() == "a"
        assert (terminal.workspace / "prod.yaml").read_text() == "password: hunter2-horse\n"
        for path in (private_home / ".local/share/derrick").rglob("*"):
            assert path.is_dir() or b"hunter2" not in path.read_bytes()

    async def test_shared_files_that_may_hold_secrets_are_copied(
        self, database: Database, workspace: Path
    ) -> None:
        """If the user lets commands see them, commands can change them, so undo needs a copy."""
        sandbox = await Sandbox.detect(share_sensitive=True)
        assert sandbox is not None
        terminal = Derrick(database, workspace, sandbox, share_sensitive=True)
        (workspace / "prod.yaml").write_text("password: hunter2-horse\n")
        await terminal.command("echo replaced > prod.yaml")
        await terminal.undo_latest()
        assert (workspace / "prod.yaml").read_text() == "password: hunter2-horse\n"

    async def test_copies_are_private(self, terminal: Derrick, private_home: Path) -> None:
        (terminal.workspace / "a").write_text("x")
        await terminal.command("rm a")
        for path in (private_home / ".local/share/derrick/checkpoints").rglob("*"):
            assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0

    async def test_hidden_files_are_not_changed_by_undoing(self, terminal: Derrick) -> None:
        (terminal.workspace / "prod.yaml").write_text("x")
        (terminal.workspace / ".git").mkdir()
        await terminal.command("rm -f prod.yaml; echo y > new")
        await terminal.undo_latest()
        assert (terminal.workspace / "prod.yaml").read_text() == "x"
        assert not (terminal.workspace / "new").exists()

    async def test_git_is_left_alone(self, terminal: Derrick) -> None:
        (terminal.workspace / "p/.git").mkdir(parents=True)
        (terminal.workspace / "p/.git/config").write_text("x")
        await terminal.command("mv p q; echo y > b")
        await terminal.undo_latest()
        assert (terminal.workspace / "q/.git/config").read_text() == "x"


class TestTwoProcesses:
    async def test_changes_by_another_are_not_taken_for_a_commands(
        self, database: Database, workspace: Path, sandbox: Sandbox
    ) -> None:
        """Each has its own checkpoints, as two `derrick` processes would."""
        first = Derrick(database, workspace, sandbox)
        second = Derrick(database, workspace, sandbox)

        async def write_while_it_runs() -> None:
            await asyncio.sleep(0.3)
            await second.write("theirs", "kept")

        await asyncio.gather(first.command("sleep 1; echo x > mine"), write_while_it_runs())
        plan = await first.undo.preview(workspace)
        while plan is not None and plan.tool != "run_command":
            await first.undo.leave(plan)
            plan = await first.undo.preview(workspace)
        assert plan is not None
        assert actions(plan) == {"mine": UndoAction.REMOVE}
        await first.undo.apply(plan, overwrite=False)
        assert (workspace / "theirs").read_text() == "kept"
        assert not (workspace / "mine").exists()

    async def test_waiting_can_be_stopped(
        self, database: Database, workspace: Path, sandbox: Sandbox
    ) -> None:
        first = Derrick(database, workspace, sandbox)
        second = Derrick(database, workspace, sandbox)
        running = asyncio.create_task(first.command("sleep 2"))
        await asyncio.sleep(0.3)
        waiting = asyncio.create_task(second.write("b", "x"))
        await asyncio.sleep(0.3)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert not (workspace / "b").exists()
        await running


class TestRestart:
    async def test_undone_by_another_process(
        self, database: Database, workspace: Path, sandbox: Sandbox
    ) -> None:
        (workspace / "a").write_text("old")
        first = Derrick(database, workspace, sandbox)
        await first.write("a", "new")
        await first.command("rm a; echo x > b")
        await database.aclose()
        async with await Database.open() as reopened:
            second = Derrick(reopened, workspace, sandbox)
            await second.undo_latest()
            assert set(look(workspace)) == {"a"}
            assert (workspace / "a").read_text() == "new"
            await second.undo_latest()
        assert (workspace / "a").read_text() == "old"

    @pytest.mark.parametrize("tool", ["write_file", "run_command"])
    async def test_killed_during_an_operation(
        self, database: Database, workspace: Path, sandbox: Sandbox, tool: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        (workspace / "a").write_text("old")
        first = Derrick(database, workspace, sandbox)

        async def killed(*_: object, **__: object) -> None: ...

        monkeypatch.setattr(first.checkpoints, "finish", killed)
        if tool == "write_file":
            await first.write("a", "new")
        else:
            await first.command("echo new > a")
        second = Derrick(database, workspace, sandbox)
        plan = await second.preview()
        assert plan.interrupted
        assert [file.path for file in plan.conflicts] == ["a"]
        # It can't tell whose changes these are, so doesn't assume.
        result = await second.undo.apply(plan, overwrite=False)
        assert result.done == []
        assert (workspace / "a").read_text().strip() == "new"

    async def test_killed_then_undone_on_purpose(
        self, derrick: Derrick, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def killed(*_: object, **__: object) -> None: ...

        monkeypatch.setattr(derrick.checkpoints, "finish", killed)
        (derrick.workspace / "a").write_text("old")
        await derrick.write("a", "new")
        await derrick.undo_latest(overwrite=True)
        assert (derrick.workspace / "a").read_text() == "old"
        assert await derrick.nothing_to_undo()


class TestBoundary:
    @pytest.mark.parametrize("path", ["../outside", "/etc/hosts", "link/x", ".git/config", ".env"])
    async def test_no_checkpoint_of_a_bad_path(self, derrick: Derrick, path: str) -> None:
        (derrick.workspace / "link").symlink_to(derrick.workspace.parent)
        result = await derrick.call("write_file", path=path, content="x")
        assert result.status is S.ERROR
        assert await derrick.nothing_to_undo()
        assert not (derrick.workspace.parent / "outside").exists()

    @pytest.mark.parametrize(
        "path", ["../victim", "a/../../victim", "/{root}/victim", "./../victim", "up/victim"]
    )
    async def test_forged_record(
        self, derrick: Derrick, tmp_path: Path, private_home: Path, path: str
    ) -> None:
        """Even if the database were tampered with."""
        victim = tmp_path / "victim"
        victim.write_text("precious")
        (derrick.workspace / "up").symlink_to(tmp_path)
        (derrick.workspace / "new").write_text("old")
        await derrick.write("new", "x")
        path = path.replace("/{root}", str(tmp_path))
        with sqlite3.connect(private_home / ".local/share/derrick/derrick.db") as db:
            db.execute("UPDATE checkpoint_files SET path = ?", (path,))
        db.close()
        try:
            await derrick.undo_latest(overwrite=True)
        except UndoError as exc:
            assert "workspace" in str(exc)
        assert victim.read_text() == "precious"

    async def test_protected_files(self, derrick: Derrick, private_home: Path) -> None:
        (derrick.workspace / ".git").mkdir()
        await derrick.write("new", "x")
        (derrick.workspace / ".git/hook").write_text("x")
        with sqlite3.connect(private_home / ".local/share/derrick/derrick.db") as db:
            db.execute("UPDATE checkpoint_files SET path = '.git/hook'")
        db.close()
        result = await derrick.undo_latest(overwrite=True)
        assert result.failed == [(".git/hook", ".git/hook is protected from changes")]
        assert (derrick.workspace / ".git/hook").exists()

    async def test_directory_replaced_by_a_link(self, derrick: Derrick, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (derrick.workspace / "d").mkdir()
        (derrick.workspace / "d/a").write_text("old")
        await derrick.write("d/a", "new")
        (derrick.workspace / "d/a").unlink()
        (derrick.workspace / "d").rmdir()
        (derrick.workspace / "d").symlink_to(outside)
        (outside / "a").write_text("new")  # looks just like what's expected
        plan = await derrick.preview()
        assert plan.conflicts
        result = await derrick.undo.apply(plan, overwrite=False)
        assert result.done == []
        assert (outside / "a").read_text() == "new"

    async def test_overwriting_through_a_link_fails(self, derrick: Derrick, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "a").write_text("precious")
        (derrick.workspace / "d").mkdir()
        (derrick.workspace / "d/a").write_text("old")
        await derrick.write("d/a", "new")
        (derrick.workspace / "d/a").unlink()
        (derrick.workspace / "d").rmdir()
        (derrick.workspace / "d").symlink_to(outside)
        result = await derrick.undo_latest(overwrite=True)
        assert [path for path, _ in result.failed] == ["d/a"]
        assert (outside / "a").read_text() == "precious"

    async def test_file_replaced_by_a_link(self, derrick: Derrick, tmp_path: Path) -> None:
        victim = tmp_path / "victim"
        victim.write_text("precious")
        path = derrick.workspace / "a"
        path.write_text("old")
        await derrick.write("a", "new")
        path.unlink()
        path.symlink_to(victim)
        assert (await derrick.preview()).conflicts
        await derrick.undo_latest(overwrite=True)
        assert victim.read_text() == "precious"
        assert not path.is_symlink()
        assert path.read_text() == "old"

    async def test_links_in_the_workspace_are_not_followed(
        self, terminal: Derrick, tmp_path: Path, private_home: Path
    ) -> None:
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside/private").write_text("hunter2")
        (terminal.workspace / "link").symlink_to(tmp_path / "outside")
        await terminal.command("unlink link")
        assert actions(await terminal.preview()) == {"link": BRING_BACK}
        await terminal.undo_latest()
        assert (terminal.workspace / "link").readlink() == tmp_path / "outside"
        for path in (private_home / ".local/share/derrick").rglob("*"):
            assert path.is_dir() or b"hunter2" not in path.read_bytes()

    async def test_only_the_terminal_may_undo(self, database: Database, workspace: Path) -> None:
        await Derrick(database, workspace, None).write("a", "x")
        browser = Derrick(database, workspace, None, origin=TaskOrigin.BROWSER)
        with pytest.raises(UndoError, match="only the terminal"):
            await browser.preview()

    async def test_not_if_files_may_not_be_changed(
        self, database: Database, workspace: Path
    ) -> None:
        writer = Derrick(database, workspace, None)
        await writer.write("a", "x")
        plan = await writer.preview()
        strict = Derrick(database, workspace, None, filesystem_write="deny")
        with pytest.raises(UndoError, match="may not change files"):
            await strict.preview()
        with pytest.raises(UndoError, match="may not change files"):
            await strict.undo.apply(plan, overwrite=False)
        assert (workspace / "a").exists()


class TestConflicts:
    async def test_found_before_anything_changes(self, derrick: Derrick) -> None:
        path = derrick.workspace / "a"
        path.write_text("old")
        await derrick.write("a", "new")
        path.write_text("the user's own work")
        plan = await derrick.preview()
        assert [file.path for file in plan.conflicts] == ["a"]
        assert path.read_text() == "the user's own work"
        result = await derrick.undo.apply(plan, overwrite=False)
        assert result.kept == [("a", "it has changed since")]
        assert path.read_text() == "the user's own work"

    async def test_overwritten_only_if_the_user_says_so(self, derrick: Derrick) -> None:
        path = derrick.workspace / "a"
        path.write_text("old")
        await derrick.write("a", "new")
        path.write_text("the user's own work")
        await derrick.undo_latest(overwrite=True)
        assert path.read_text() == "old"

    async def test_rest_are_undone(self, terminal: Derrick) -> None:
        for name in "abc":
            (terminal.workspace / name).write_text("old")
        await terminal.command("for i in a b c; do echo new > $i; done; echo new > d")
        (terminal.workspace / "b").write_text("mine")
        (terminal.workspace / "d").write_text("mine")
        plan = await terminal.preview()
        assert [file.path for file in plan.conflicts] == ["b", "d"]
        await terminal.undo.apply(plan, overwrite=False)
        texts = [(terminal.workspace / name).read_text() for name in "abcd"]
        assert texts == ["old", "mine", "old", "mine"]

    @pytest.mark.parametrize("overwrite", [False, True])
    async def test_change_while_the_user_decides(self, derrick: Derrick, overwrite: bool) -> None:
        """Agreeing to lose one change isn't agreeing to lose a later one."""
        path = derrick.workspace / "a"
        path.write_text("old")
        await derrick.write("a", "new")
        plan = await derrick.preview()
        path.write_text("even newer")
        result = await derrick.undo.apply(plan, overwrite=overwrite)
        assert result.kept == [("a", "it has changed since")]
        assert path.read_text() == "even newer"

    async def test_created_file_that_was_edited_is_not_removed(self, derrick: Derrick) -> None:
        await derrick.write("a", "new")
        (derrick.workspace / "a").write_text("improved")
        await derrick.undo_latest()
        assert (derrick.workspace / "a").read_text() == "improved"

    async def test_deleted_file_that_was_recreated(self, terminal: Derrick) -> None:
        (terminal.workspace / "a").write_text("old")
        await terminal.command("rm a")
        (terminal.workspace / "a").write_text("mine")
        await terminal.undo_latest()
        assert (terminal.workspace / "a").read_text() == "mine"

    async def test_already_undone_by_hand(self, derrick: Derrick) -> None:
        path = derrick.workspace / "a"
        path.write_text("old")
        path.chmod(0o644)
        await derrick.write("a", "new")
        path.write_text("old")
        assert await derrick.nothing_to_undo()

    async def test_changed_permissions_count(self, derrick: Derrick) -> None:
        (derrick.workspace / "a").write_text("old")
        await derrick.write("a", "new")
        (derrick.workspace / "a").chmod(0o700)
        assert (await derrick.preview()).conflicts

    async def test_leaving_it(self, derrick: Derrick) -> None:
        await derrick.write("first", "x")
        await derrick.write("second", "x")
        await derrick.undo.leave(await derrick.preview())
        assert actions(await derrick.preview()) == {"first": REMOVE}
        assert (derrick.workspace / "second").exists()


class TestFailures:
    @pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
    async def test_some_files(self, terminal: Derrick) -> None:
        for name in ("good", "bad"):
            (terminal.workspace / name).mkdir()
            (terminal.workspace / name / "a").write_text("old")
        await terminal.command("echo new > good/a; echo new > bad/a")
        (terminal.workspace / "bad").chmod(0o500)
        result = await terminal.undo_latest()
        assert result.done == ["good/a"]
        assert result.failed == [("bad/a", "Permission denied")]
        assert (terminal.workspace / "bad/a").read_text() == "new\n"  # still whole
        entries = await terminal.audit.entries(terminal.task.id)
        assert (entries[-1].tool, entries[-1].status) == ("undo", "error")
        # Once the problem is fixed, trying again does the rest.
        (terminal.workspace / "bad").chmod(0o700)
        plan = await terminal.preview()
        assert actions(plan) == {"bad/a": RESTORE}
        assert not plan.conflicts
        await terminal.undo.apply(plan, overwrite=False)
        assert (terminal.workspace / "bad/a").read_text() == "old"

    @pytest.mark.parametrize("damage", ["removed", "altered"])
    async def test_damaged_copy_never_replaces_a_file(
        self, derrick: Derrick, private_home: Path, damage: str
    ) -> None:
        path = derrick.workspace / "a"
        path.write_text("old")
        await derrick.write("a", "new")
        (copy,) = (
            p
            for p in (private_home / ".local/share/derrick/checkpoints/contents").rglob("*")
            if p.is_file()
        )
        if damage == "removed":
            copy.unlink()
        else:
            copy.write_text("rubbish")
        result = await derrick.undo_latest()
        ((failed, why),) = result.failed
        assert failed == "a"
        assert "saved copy" in why
        assert look(derrick.workspace)["a"][1] == b"new".hex()
        assert list(look(derrick.workspace)) == ["a"]  # nothing left behind

    async def test_disk_fills_up(self, derrick: Derrick, monkeypatch: pytest.MonkeyPatch) -> None:
        path = derrick.workspace / "a"
        path.write_text("old")
        await derrick.write("a", "new")
        plan = await derrick.preview()

        def full(*_: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(derrick.checkpoints.contents, "copy", full)
        result = await derrick.undo.apply(plan, overwrite=False)
        assert result.failed == [("a", "No space left on device")]
        assert path.read_text() == "new"
        assert list(look(derrick.workspace)) == ["a"]


class TestNotRun:
    """Anything that can't be made undoable doesn't run, unless the user says so."""

    async def test_if_the_project_cannot_be_locked(
        self, derrick: Derrick, private_home: Path
    ) -> None:
        (derrick.workspace / "a").write_text("old")
        locks = private_home / ".local/share/derrick/checkpoints/locks"
        locks.parent.mkdir(parents=True, exist_ok=True)
        locks.write_text("not a directory")
        result = await derrick.call("write_file", path="a", content="new")
        assert result.status is S.ERROR
        assert "not run, because the project couldn't be locked" in (result.error or "")
        assert (derrick.workspace / "a").read_text() == "old"
        with pytest.raises(UndoError, match="couldn't be locked"):
            await derrick.undo.preview(derrick.workspace)

    async def test_if_the_copy_fails(
        self, derrick: Derrick, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (derrick.workspace / "a").write_text("old")

        def full(*_: object) -> str:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(derrick.checkpoints.contents, "add", full)
        result = await derrick.call("write_file", path="a", content="new")
        assert result.status is S.ERROR
        assert "not run, because it couldn't be undone: No space left" in (result.error or "")
        assert (derrick.workspace / "a").read_text() == "old"

    async def test_if_the_checkpoint_cannot_be_recorded(
        self, terminal: Derrick, database: Database
    ) -> None:
        (terminal.workspace / "a").write_text("old")
        async with database.engine.begin() as connection:
            await connection.exec_driver_sql("DROP TABLE checkpoints")
        for name, arguments in (
            ("write_file", {"path": "a", "content": "new"}),
            ("run_command", {"command": "rm a"}),
        ):
            result = await terminal.call(name, **arguments)
            assert result.status is S.ERROR
            assert "database failed" in (result.error or "")
        assert (terminal.workspace / "a").read_text() == "old"

    async def test_if_the_decision_cannot_be_recorded(
        self, terminal: Derrick, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (terminal.workspace / "a").write_text("old")

        async def broken(*_: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(terminal.audit, "record_decision", broken)
        with pytest.raises(OSError, match="disk full"):
            await terminal.call("run_command", command="rm a")
        assert (terminal.workspace / "a").read_text() == "old"

    async def test_undo_if_it_cannot_be_recorded(
        self, derrick: Derrick, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (derrick.workspace / "a").write_text("old")
        await derrick.write("a", "new")

        async def broken(*_: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(derrick.audit, "record_decision", broken)
        with pytest.raises(UndoError, match="nothing was changed"):
            await derrick.undo_latest()
        assert (derrick.workspace / "a").read_text() == "new"


class TestIrreversible:
    NEEDED = Permission.FILESYSTEM_IRREVERSIBLE

    @pytest.mark.parametrize(
        "limits", [CheckpointSettings(max_files=2), CheckpointSettings(max_megabytes=1)]
    )
    async def test_project_too_big(
        self, database: Database, workspace: Path, sandbox: Sandbox, limits: CheckpointSettings
    ) -> None:
        for name in "abc":
            (workspace / name).write_bytes(b"x" * 400_000)
        derrick = Derrick(
            database, workspace, sandbox, limits=limits,
            process_execute="allow", filesystem_destroy="allow", filesystem_write="allow",
        )  # fmt: skip
        derrick.context.answer = PermissionDecision.ALLOW_FOR_SESSION
        for _ in range(2):  # every time, whatever the settings and earlier answers say
            await derrick.command("echo hi")
        assert len(derrick.context.asked) == 2
        assert self.NEEDED in derrick.context.asked[0]
        await derrick.write("d", "small")  # one file is no problem
        assert len(derrick.context.asked) == 2

    async def test_strange_file(self, terminal: Derrick) -> None:
        os.mkfifo(terminal.workspace / "pipe")
        await terminal.command("echo hi")
        assert self.NEEDED in terminal.context.asked[0]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
    @pytest.mark.parametrize("kind", ["file", "directory"])
    async def test_unreadable(self, terminal: Derrick, kind: str) -> None:
        path = terminal.workspace / "x"
        path.mkdir() if kind == "directory" else path.touch()
        path.chmod(0)
        await terminal.command("echo hi")
        path.chmod(0o700)
        assert self.NEEDED in terminal.context.asked[0]

    async def test_refused(self, database: Database, workspace: Path, sandbox: Sandbox) -> None:
        (workspace / "a").write_text("x")
        os.mkfifo(workspace / "pipe")
        derrick = Derrick(
            database, workspace, sandbox, process_execute="allow", filesystem_destroy="allow"
        )
        derrick.context.answer = PermissionDecision.DENY
        result = await derrick.call("run_command", command="rm a")
        assert result.status is S.DENIED
        assert (workspace / "a").exists()

    async def test_ordinary_call_needs_nothing_more(self, terminal: Derrick) -> None:
        await terminal.command("echo hi")
        assert terminal.context.asked == [
            {Permission.PROCESS_EXECUTE, Permission.FILESYSTEM_DESTROY}
        ]


class TestRecords:
    async def test_what_is_kept(self, derrick: Derrick, private_home: Path) -> None:
        (derrick.workspace / "a").write_text("the old secret text")
        await derrick.write("a", "new")
        await derrick.write("b", "x")
        database = private_home / ".local/share/derrick/derrick.db"
        with sqlite3.connect(database) as db:
            db.row_factory = sqlite3.Row
            first, _ = db.execute("SELECT * FROM checkpoints ORDER BY number").fetchall()
            files = db.execute("SELECT * FROM checkpoint_files ORDER BY path").fetchall()
        db.close()
        operation, _ = await derrick.audit.entries(derrick.task.id)
        assert first["operation_id"] == operation.id
        assert (first["session_id"], first["status"]) == ("the-session", "undoable")
        assert first["created_at"]
        assert [(f["path"], f["existed"]) for f in files] == [("a", 1), ("b", 0)]
        await derrick.undo_latest()
        with sqlite3.connect(database) as db:
            statuses = db.execute("SELECT status FROM checkpoints ORDER BY number").fetchall()
            assert statuses == [("undoable",), ("undone",)]
            restored = db.execute("SELECT status FROM checkpoint_files ORDER BY path").fetchall()
            assert restored == [("pending",), ("restored",)]
            dump = "".join(db.iterdump())
        db.close()
        assert "the old secret text" not in dump
        undo = (await derrick.audit.entries(derrick.task.id))[-1]
        assert (undo.tool, undo.decided_by, undo.status) == ("undo", "user", "success")
        assert json.loads(undo.arguments)["paths"] == ["b"]

    async def test_old_ones_expire(
        self, derrick: Derrick, monkeypatch: pytest.MonkeyPatch, private_home: Path
    ) -> None:
        monkeypatch.setattr("derrick_engine.checkpoints.checkpoints.KEPT_PER_WORKSPACE", 2)
        for text in ("1", "2", "3", "4"):
            await derrick.write("a", text)
        for _ in range(2):
            await derrick.undo_latest()
        assert (derrick.workspace / "a").read_text() == "2"
        assert await derrick.nothing_to_undo()

    @pytest.mark.parametrize("found", ["the session", "unknown", "failing"])
    async def test_some_are_kept_beyond_the_number(
        self,
        database: Database,
        workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        private_home: Path,
        found: str,
    ) -> None:
        # Kept if their session must be kept, and if that can't be told. Never lost by mistake.
        async def keep() -> set[str] | None:
            if found == "failing":
                raise RuntimeError("the database is busy")
            return {"the-session"} if found == "the session" else None

        monkeypatch.setattr("derrick_engine.checkpoints.checkpoints.KEPT_PER_WORKSPACE", 2)
        derrick = Derrick(database, workspace, None, keep=keep)
        for text in ("1", "2", "3", "4"):
            await derrick.write("a", text)
        for _ in range(4):
            await derrick.undo_latest()
        assert not (workspace / "a").exists()

    async def test_others_still_expire(
        self,
        database: Database,
        workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        private_home: Path,
    ) -> None:
        async def keep() -> set[str]:
            return {"another session"}

        monkeypatch.setattr("derrick_engine.checkpoints.checkpoints.KEPT_PER_WORKSPACE", 2)
        derrick = Derrick(database, workspace, None, keep=keep)
        for text in ("1", "2", "3", "4"):
            await derrick.write("a", text)
        for _ in range(2):
            await derrick.undo_latest()
        assert await derrick.nothing_to_undo()

    async def test_unneeded_copies_are_removed(
        self, derrick: Derrick, database: Database, private_home: Path
    ) -> None:
        for text in ("1", "2", "3"):
            await derrick.write("a", text)
        await derrick.undo_latest()  # "2" isn't needed any more
        copies = [
            path
            for path in (private_home / ".local/share/derrick/checkpoints/contents").rglob("*")
            if path.is_file()
        ]
        assert len(copies) == 2
        old = time.time() - 3 * 24 * 60 * 60
        for copy in copies:
            os.utime(copy, (old, old))
        later = Derrick(database, derrick.workspace, None)
        await later.write("z", "z")
        (left,) = (copy for copy in copies if copy.exists())
        assert left.read_text() == "1"

    async def test_unfinished_command_keeps_its_copies(
        self, terminal: Derrick, database: Database, sandbox: Sandbox, private_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        (terminal.workspace / "a").write_text("old")

        async def killed(*_: object, **__: object) -> None: ...

        monkeypatch.setattr(terminal.checkpoints, "finish", killed)
        await terminal.command("rm a")
        old = time.time() - 3 * 24 * 60 * 60
        for path in (private_home / ".local/share/derrick/checkpoints").rglob("*"):
            os.utime(path, (old, old))
        later = Derrick(database, terminal.workspace, sandbox)
        await later.write("z", "z")
        await later.undo_latest()
        await later.undo_latest(overwrite=True)
        assert (terminal.workspace / "a").read_text() == "old"

    async def test_unchanged_files_are_not_read_again(
        self, terminal: Derrick, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (terminal.workspace / "a").write_text("x")
        await asyncio.sleep(2.1)
        await terminal.command("echo hi")

        def unwanted(*_: object) -> str:
            raise AssertionError("read again")

        monkeypatch.setattr(terminal.checkpoints.contents, "add", unwanted)
        await terminal.command("echo hi")
        assert await terminal.nothing_to_undo()

    async def test_disguised_change_is_noticed(self, terminal: Derrick) -> None:
        """Programs can set a file's modification time, so it can't be relied on."""
        path = terminal.workspace / "a"
        path.write_text("x")
        await asyncio.sleep(2.1)
        await terminal.command("echo hi")
        await terminal.command("touch -r a /tmp/t; printf y > a; touch -r /tmp/t a")
        assert path.read_text() == "y"
        await terminal.undo_latest()
        assert path.read_text() == "x"

    async def test_recent_changes_are_read_again(self, workspace: Path) -> None:
        """Another change straight after could leave it looking the same."""
        path = workspace / "a"
        path.write_text("x")
        for wait, known in ((0, False), (2.1, True)):
            await asyncio.sleep(wait)
            read = Identify(None, {})
            with path.open("rb") as file:
                read("a", os.fstat(file.fileno()), file)
            assert ("a" in read.known) is known
