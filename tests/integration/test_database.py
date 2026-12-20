"""Upgrading, and what happens when the database can't be used. It is never deleted."""

import asyncio
import os
import signal
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from derrick_engine.checkpoints import Checkpoints
from derrick_engine.config import CheckpointSettings
from derrick_engine.contracts import StepRun, TaskOrigin
from derrick_engine.instructions import InstructionApprovals
from derrick_engine.memory import MemoryStore
from derrick_engine.plans import PlanStore, StepStore
from derrick_engine.sessions import SessionError, SessionStore
from derrick_engine.storage import Database, StorageError, database

pytestmark = pytest.mark.anyio

OLD = Path(__file__).parents[1] / "data/derrick-0.1.sql"
PROJECT = Path("/home/user/project")


def make_old(path: Path) -> Path:
    """A database as Derrick 0.1 left it."""
    with sqlite3.connect(path) as connection:
        connection.executescript(OLD.read_text())
    connection.close()
    return path


def look(path: Path) -> tuple[int, list[str], list[tuple[object, ...]]]:
    """Its version, tables and saved messages, read without Derrick."""
    connection = sqlite3.connect(path)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = sorted(
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        )
        rows = connection.execute("SELECT * FROM messages ORDER BY position").fetchall()
    finally:
        connection.close()
    return version, tables, rows


class TestUpgrade:
    async def test_from_2_adds_plans(self, tmp_path: Path) -> None:
        """A database as Derrick 1.0 left it: no plans yet, everything else kept."""
        path = tmp_path / "derrick.db"
        async with await Database.open(path) as db:
            await MemoryStore(db).add(PROJECT, "we use tabs")
        with sqlite3.connect(path) as connection:
            connection.execute("DROP TABLE plans")
            connection.execute("DROP TABLE plan_steps")
            connection.execute("DROP TABLE plan_attempts")
            connection.execute("PRAGMA user_version = 2")
        connection.close()
        before = look(path)
        async with await Database.open(path) as db:
            assert [m.text for m in await MemoryStore(db).list(PROJECT)] == ["we use tabs"]
            assert list(await PlanStore(db).for_workspace(PROJECT)) == []
        version, tables, _ = look(path)
        assert version == database.SCHEMA_VERSION == 5
        assert set(tables) == set(before[1]) | {"plans", "plan_steps", "plan_attempts"}
        assert look(tmp_path / "derrick.db.2.backup")[:2] == before[:2]

    async def test_from_3_adds_plan_steps(self, tmp_path: Path) -> None:
        """A database as M1 left it: plans, but no steps being carried out."""
        path = tmp_path / "derrick.db"
        async with await Database.open(path) as db:
            await MemoryStore(db).add(PROJECT, "we use tabs")
        with sqlite3.connect(path) as connection:
            connection.execute("DROP TABLE plan_steps")
            connection.execute("DROP TABLE plan_attempts")
            connection.execute("PRAGMA user_version = 3")
        connection.close()
        before = look(path)
        async with await Database.open(path) as db:
            assert [m.text for m in await MemoryStore(db).list(PROJECT)] == ["we use tabs"]
            assert await StepStore(db).steps("nothing") == []
        version, tables, _ = look(path)
        assert version == 5
        assert set(tables) == set(before[1]) | {"plan_steps", "plan_attempts"}
        assert look(tmp_path / "derrick.db.3.backup")[:2] == before[:2]

    async def test_from_4_adds_attempts_and_keeps_steps(self, tmp_path: Path) -> None:
        """A database as M2a left it: steps being carried out, but no record of attempts."""
        path = tmp_path / "derrick.db"
        async with await Database.open(path) as db:
            await MemoryStore(db).add(PROJECT, "we use tabs")
        with sqlite3.connect(path) as connection:
            connection.execute("DROP TABLE plan_attempts")
            connection.execute(
                "INSERT INTO plan_steps VALUES ('p', 's1', 0, 'pending', 0, NULL, ?)",
                (StepRun(plan_id="p", step_id="s1", position=0).model_dump_json(),),
            )
            connection.execute("PRAGMA user_version = 4")
        steps_before = connection.execute("SELECT * FROM plan_steps").fetchall()
        connection.close()
        before = look(path)
        async with await Database.open(path) as db:
            [kept] = await StepStore(db).steps("p")
            assert kept.step_id == "s1"
            assert await StepStore(db).attempts("p", "s1") == []
        version, tables, rows = look(path)
        assert version == 5
        assert set(tables) == set(before[1]) | {"plan_attempts"}
        assert rows == before[2]
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("SELECT * FROM plan_steps").fetchall() == steps_before
        assert look(tmp_path / "derrick.db.4.backup")[:2] == before[:2]

    async def test_from_0_1(self, tmp_path: Path) -> None:
        path = make_old(tmp_path / "derrick.db")
        before = look(path)
        assert before[0] == 1
        async with await Database.open(path) as db:
            sessions = SessionStore(db, TaskOrigin.CLI)
            [session] = await sessions.list()
            assert session.title == "fix the parser"
            messages = await sessions.load(session.id)
            assert [m.content for m in messages] == [
                "fix the parser",
                "Fixed it.",
                "and add a test",
            ]
            assert (await InstructionApprovals.load(db)).is_approved(PROJECT, "Use tabs.")
            memories = MemoryStore(db)
            await memories.add(PROJECT, "we use tabs")
            assert [m.text for m in await memories.list(PROJECT)] == ["we use tabs"]
            Checkpoints(db, CheckpointSettings())
        version, tables, rows = look(path)
        assert version == database.SCHEMA_VERSION
        assert set(before[1]) < set(tables)
        assert rows == before[2]

        copy = tmp_path / "derrick.db.1.backup"
        assert look(copy) == before
        assert copy.stat().st_mode & 0o777 == 0o600

    async def test_opening_again_changes_nothing(self, tmp_path: Path) -> None:
        path = make_old(tmp_path / "derrick.db")
        await (await Database.open(path)).aclose()
        copy = (tmp_path / "derrick.db.1.backup").read_bytes()
        upgraded = look(path)
        await (await Database.open(path)).aclose()
        assert look(path) == upgraded
        assert (tmp_path / "derrick.db.1.backup").read_bytes() == copy

    async def test_all_or_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = make_old(tmp_path / "derrick.db")
        before = look(path)

        def fails_halfway(connection: object) -> None:
            connection.exec_driver_sql("CREATE TABLE half (x)")  # type: ignore[attr-defined]
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setitem(database.UPGRADES, 2, fails_halfway)
        with pytest.raises(StorageError, match="disk is full"):
            await Database.open(path)
        assert look(path) == before  # no table "half", and none of the new ones

        monkeypatch.undo()
        await (await Database.open(path)).aclose()
        assert look(path)[0] == database.SCHEMA_VERSION

    async def test_killed_while_upgrading(self, tmp_path: Path) -> None:
        path = make_old(tmp_path / "derrick.db")
        before = look(path)
        code = f"""
import asyncio, sys, time
from derrick_engine.storage import Database, database
import derrick_engine.host  # every table
def stuck(connection):
    connection.exec_driver_sql("CREATE TABLE half (x)")
    print("upgrading", flush=True)
    time.sleep(60)
database.UPGRADES[2] = stuck
asyncio.run(Database.open(__import__("pathlib").Path({str(path)!r})))
"""
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE
        )
        assert process.stdout is not None
        assert await process.stdout.readline() == b"upgrading\n"
        os.kill(process.pid, signal.SIGKILL)
        await process.wait()
        assert look(path) == before
        await (await Database.open(path)).aclose()
        assert look(path)[0] == database.SCHEMA_VERSION
        assert look(path)[2] == before[2]

    async def test_newer_is_refused_and_left(self, tmp_path: Path) -> None:
        path = tmp_path / "derrick.db"
        with sqlite3.connect(path) as connection:
            connection.execute(f"PRAGMA user_version = {database.SCHEMA_VERSION + 1}")
        connection.close()
        before = path.read_bytes()
        with pytest.raises(StorageError, match="newer version of Derrick"):
            await Database.open(path)
        assert path.read_bytes() == before


def damage(path: Path, keep: int = 4096) -> None:
    """Overwrite all but the first `keep` bytes, as a failing disk might, leaving the header."""
    data = bytearray(path.read_bytes())
    data[keep:] = os.urandom(len(data) - keep)
    path.write_bytes(bytes(data))


class TestDamaged:
    async def test_not_a_database(self, tmp_path: Path) -> None:
        path = tmp_path / "derrick.db"
        path.write_text("hello " * 1000)
        with pytest.raises(StorageError, match="damaged") as caught:
            await Database.open(path)
        assert "mv " in str(caught.value)
        assert path.read_text() == "hello " * 1000

    async def test_not_upgraded_if_damaged(self, tmp_path: Path) -> None:
        path = make_old(tmp_path / "derrick.db")
        with sqlite3.connect(path) as connection:
            connection.executemany(
                "INSERT INTO messages (session_id, position, data) VALUES ('s-old-1', ?, ?)",
                [(position, "x" * 500) for position in range(3, 300)],
            )
        connection.close()
        damage(path)
        before = path.read_bytes()
        with pytest.raises(StorageError, match="damaged"):
            await Database.open(path)
        assert path.read_bytes() == before
        assert not (tmp_path / "derrick.db.1.backup").exists()

    async def test_damage_found_later_is_reported(self, tmp_path: Path) -> None:
        path = tmp_path / "derrick.db"
        async with await Database.open(path):
            pass
        # The tables' descriptions are in the pages it starts with; damage only what comes after.
        empty = path.stat().st_size
        async with await Database.open(path) as db:
            store = SessionStore(db, TaskOrigin.CLI)
            from derrick_engine.contracts import UserMessage

            for number in range(100):
                await store.append(
                    f"s{number}", [UserMessage(content="x" * 2000)], position=0, workspace=None
                )
        damage(path, keep=empty)
        async with await Database.open(path) as db:
            with pytest.raises(SessionError):
                await SessionStore(db, TaskOrigin.CLI).list(limit=1000)


class TestBusy:
    async def test_waits_then_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = make_old(tmp_path / "derrick.db")
        monkeypatch.setattr(database, "BUSY_MILLISECONDS", 100)
        other = sqlite3.connect(path, isolation_level=None)
        other.execute("BEGIN EXCLUSIVE")
        try:
            with pytest.raises(StorageError, match="busy"):
                await Database.open(path)
        finally:
            other.execute("ROLLBACK")
            other.close()
        await (await Database.open(path)).aclose()
