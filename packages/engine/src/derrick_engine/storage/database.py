"""The SQLite database."""

import asyncio
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self
from uuid import uuid4

from sqlalchemy import URL, Connection, MetaData, create_engine, event
from sqlalchemy.exc import DatabaseError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

metadata = MetaData()

SCHEMA_VERSION = 5
"""1 was Derrick 0.1. 2 added memories and checkpoints. 3 added plans. 4 added their steps. 5
added each attempt at a step.

Raise it when the tables change, and add a step to `UPGRADES`.
"""

UPGRADES: dict[int, Callable[[Connection], None]] = {
    2: lambda connection: None,  # only new tables, which `create_all` adds
    3: lambda connection: None,  # only new tables, which `create_all` adds
    4: lambda connection: None,  # only new tables, which `create_all` adds
    5: lambda connection: None,  # only new tables, which `create_all` adds
}
"""Each changes a database from the version before. All of an upgrade is one transaction."""

BUSY_MILLISECONDS = 5000
"""How long to wait for another Derrick process that is writing."""


class StorageError(Exception):
    """The database cannot be used. The message is safe to show."""


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME", "")
    # The XDG specification says to ignore relative paths.
    root = Path(base) if Path(base).is_absolute() else Path.home() / ".local/share"
    return root / "derrick"


class Database:
    """Shared by every Derrick process. Use `open`, then close it or use `async with`."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    @classmethod
    async def open(cls, path: Path | None = None) -> Self:
        """Open or create a database, by default in the data directory.

        Only the user can read it, because it records what they do.
        """
        path = path or data_dir() / "derrick.db"
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600))
        except OSError as exc:
            raise StorageError(f"cannot open {path}: {exc.strerror}") from None

        await asyncio.to_thread(_prepare, path)
        engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(path)))
        event.listen(engine.sync_engine, "connect", _configure)
        return cls(engine)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self.engine.dispose()


def describe(exc: BaseException, path: Path) -> str:
    """What is wrong with the database, safe to show. Never suggests deleting it."""
    error = getattr(exc, "orig", exc)
    words = str(error).lower()
    if isinstance(exc, OperationalError | sqlite3.OperationalError):
        if "locked" in words or "busy" in words:
            return f"{path} is busy: another Derrick may be using it. Try again in a moment"
        if "disk is full" in words or "database or disk is full" in words:
            return f"{path} can't be written, because the disk is full"
        if "readonly" in words or "read-only" in words or "unable to open" in words:
            return f"{path} can't be opened for writing. Check its permissions"
    damaged = any(word in words for word in ("malformed", "not a database", "damaged", "corrupt"))
    operational = isinstance(exc, OperationalError | sqlite3.OperationalError)
    if damaged or (isinstance(exc, DatabaseError | sqlite3.DatabaseError) and not operational):
        return (
            f"{path} is damaged, so Derrick can't use it. It has been left as it is. To start "
            f"afresh and keep it, rename it: mv {path} {path}.damaged"
        )
    return f"cannot open {path}: {type(exc).__name__}"


def _prepare(path: Path) -> None:
    """Create or upgrade the tables, in one transaction. Raises `StorageError`.

    Before an upgrade, a copy is made next to the database. If anything fails, the database is
    left as it was.
    """
    # A connection of its own, as Python's sqlite3 would otherwise commit each change to the
    # tables at once, so a failed upgrade could leave half of one.
    engine = create_engine(URL.create("sqlite", database=str(path)), poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def connect(connection: Any, _: object) -> None:
        # The driver must not start transactions of its own: the "begin"
        # listener below starts every one, so that table changes are inside it.
        connection.isolation_level = None
        # Not the journal mode yet, which would change a newer version's file.
        connection.execute(f"PRAGMA busy_timeout = {BUSY_MILLISECONDS}")

    @event.listens_for(engine, "begin")
    def begin(connection: Connection) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")  # one process upgrades at a time

    try:
        with engine.connect() as connection:
            with connection.begin():
                version = _version(connection, path)
                if 0 < version < SCHEMA_VERSION:
                    _check(connection, path)
            if 0 < version < SCHEMA_VERSION:
                _back_up(path, version)
            with connection.begin():
                version = _version(connection, path)  # another process may have upgraded it
                for step in range(version + 1, SCHEMA_VERSION + 1) if version else ():
                    UPGRADES[step](connection)
                metadata.create_all(connection)
                connection.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")
            # Outside a transaction, which SQLAlchemy would start.
            raw = connection.connection.dbapi_connection
            assert raw is not None  # noqa: S101 - the connection is open
            raw.execute("PRAGMA journal_mode = WAL")
    except (SQLAlchemyError, sqlite3.Error) as exc:
        raise StorageError(describe(exc, path)) from None
    finally:
        engine.dispose()


def _version(connection: Connection, path: Path) -> int:
    version = int(connection.exec_driver_sql("PRAGMA user_version").scalar() or 0)
    if version > SCHEMA_VERSION:
        raise StorageError(f"{path} is from a newer version of Derrick. Update Derrick to use it")
    return version


def _check(connection: Connection, path: Path) -> None:
    """Upgrading a damaged database could damage it more."""
    if connection.exec_driver_sql("PRAGMA quick_check").scalar() != "ok":
        raise StorageError(describe(sqlite3.DatabaseError("damaged"), path))


def _back_up(path: Path, version: int) -> None:
    """Copy the database before upgrading it. An earlier copy of this version is kept."""
    copy = path.with_name(f"{path.name}.{version}.backup")
    if copy.exists():
        return
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        os.close(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600))
        with sqlite3.connect(path) as source, sqlite3.connect(temporary) as target:
            source.backup(target)
        source.close()
        target.close()
        temporary.replace(copy)
    except (OSError, sqlite3.Error) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else type(exc).__name__
        raise StorageError(
            f"{path} needs upgrading, but couldn't be copied first ({reason}), so it was left "
            "as it is"
        ) from None
    finally:
        temporary.unlink(missing_ok=True)


def _configure(connection: Any, _: object) -> None:
    cursor = connection.cursor()
    cursor.execute(f"PRAGMA busy_timeout = {BUSY_MILLISECONDS}")  # wait for other processes
    cursor.execute("PRAGMA journal_mode = WAL")  # read while another process writes
    cursor.close()
