"""Runs commands in isolation, using bubblewrap."""

import asyncio
import codecs
import logging
import shutil
from asyncio.subprocess import DEVNULL, PIPE, STDOUT, Process
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self

from derrick_engine.sandbox.limits import Limits
from derrick_engine.sandbox.programs import Programs, find_programs, project_environment
from derrick_engine.sandbox.scan import PROTECTED_NAMES, Found, Identity, scan
from derrick_engine.sandbox.workspace import Workspace

logger = logging.getLogger(__name__)

# Fixed, so that a program planted in the user's PATH can't take bubblewrap's place.
_TRUSTED_PATH = "/usr/bin:/bin:/usr/local/bin"
_SYSTEM_LINKS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
# What programs need to start, find each other, and look up the user's name.
_SYSTEM_FILES = (
    "/etc/alternatives",
    "/etc/group",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/localtime",
    "/etc/nsswitch.conf",
    "/etc/passwd",
)
_PATH = "/usr/local/bin:/usr/bin:/bin"
_CHECK_TIMEOUT = 10
_DISK_CHECK_SECONDS = 0.5


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    output: str
    """Standard output and standard error, in the order they were written."""
    truncated: bool
    problem: str | None = None
    """Why it failed, if Derrick's limits may be the reason."""


class Sandbox:
    """Commands can change the workspace, and read the system's programs.

    They have no network, and cannot see the user's other files, environment variables
    or processes. Files that hold secrets look empty. Memory, CPU, processes and disk
    use are limited.
    """

    def __init__(
        self,
        bubblewrap: str,
        limits: Limits | None = None,
        programs: Programs | None = None,
        *,
        share_git: bool = False,
        share_sensitive: bool = False,
    ) -> None:
        """Commands can't see `.git`, unless `share_git`, because it can hold secrets that were
        committed in the past. Nor what files that may hold secrets contain, unless
        `share_sensitive`.
        """
        self._bubblewrap = bubblewrap
        self.limits = limits or Limits.detect(None)
        self._programs = programs or Programs()
        self._share_git = share_git
        self._share_sensitive = share_sensitive

    @classmethod
    async def detect(
        cls,
        programs: Iterable[Path] = (),
        *,
        share_git: bool = False,
        share_sensitive: bool = False,
    ) -> Self | None:
        """Return a sandbox, or None if one doesn't work on this machine.

        Bubblewrap can be installed but blocked by the system, so this tries it.
        `programs` are directories of extra programs that commands may use.
        """
        path = shutil.which("bwrap", path=_TRUSTED_PATH)
        if path is None:
            return None
        found = await asyncio.to_thread(find_programs, programs)
        # The strongest limits come from systemd, but not every system has it.
        for limits in Limits.options(shutil.which("systemd-run", path=_TRUSTED_PATH)):
            sandbox = cls(path, limits, found, share_git=share_git, share_sensitive=share_sensitive)
            if await sandbox._works():
                if not limits.whole_command:
                    logger.warning("Only each process's memory is limited, not their total")
                return sandbox
        return None

    async def _works(self) -> bool:
        with TemporaryDirectory(prefix="derrick-") as directory:
            try:
                async with asyncio.timeout(_CHECK_TIMEOUT):
                    result = await self.run("echo works", Workspace(Path(directory)))
            except (OSError, TimeoutError):
                return False
        if result.output.strip() != "works":
            logger.info("The sandbox does not work: %s", result.output.strip()[:200])
            return False
        return True

    async def run(
        self,
        command: str,
        workspace: Workspace,
        *,
        writable: bool = True,
        git: bool = False,
        project_programs: bool = False,
        max_output: int = 20_000,
        on_output: Callable[[str], None] = lambda text: None,
    ) -> CommandResult:
        """Run a shell command. If cancelled, kills it and everything it started.

        Unless `writable`, it can only read the workspace. With `git`, it can read `.git`. With
        `project_programs`, the project's own environment, if it has one, comes first on PATH:
        only for the model's commands, because the project can put any program there.
        """
        found = await asyncio.to_thread(scan, workspace.root)
        environment = (
            await asyncio.to_thread(project_environment, workspace.root)
            if project_programs
            else None
        )
        with _empty() as empty:
            return await self._run(
                [
                    *self._arguments(workspace, found, empty, writable, git, environment),
                    "/bin/sh",
                    "-c",
                    command,
                ],
                workspace.root,
                _Output(max_output, on_output),
            )

    async def _run(
        self, arguments: Sequence[str], directory: Path, output: "_Output"
    ) -> CommandResult:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            stdin=DEVNULL,
            stdout=PIPE,
            stderr=STDOUT,
            env=self.limits.environment,  # for systemd-run; the command gets none of it
            start_new_session=True,
        )
        assert process.stdout is not None  # noqa: S101 - because of PIPE
        disk = asyncio.create_task(self._stop_if_disk_fills(process, directory))
        try:
            while chunk := await process.stdout.read(8192):
                output.add(chunk)
            exit_code = await process.wait()
        finally:
            disk.cancel()
            if process.returncode is None:
                # Bubblewrap is the first process in its own process namespace, so when
                # it dies the kernel kills everything inside.
                process.kill()
                await process.wait()
        text, truncated = output.finish()
        if disk.done() and not disk.cancelled() and disk.result():
            problem: str | None = "stopped because the disk was nearly full"
        else:
            problem = self.limits.explain(exit_code)
        return CommandResult(exit_code, text, truncated, problem)

    async def _stop_if_disk_fills(self, process: Process, directory: Path) -> bool:
        try:
            floor = self.limits.disk_floor(shutil.disk_usage(directory).free)
            while True:
                await asyncio.sleep(_DISK_CHECK_SECONDS)
                if shutil.disk_usage(directory).free < floor:
                    break
        except OSError:  # the directory is gone
            return False
        if process.returncode is None:
            process.kill()
        return True

    def _arguments(
        self,
        workspace: Workspace,
        found: Found,
        empty: Path,
        writable: bool,
        git: bool,
        environment: Path | None = None,
    ) -> list[str]:
        root = str(workspace.root)
        first = [str(environment)] if environment is not None else []
        search_path = ":".join([*first, *map(str, self._programs.searched), _PATH])
        arguments = [
            *self.limits.outer,
            self._bubblewrap,
            # New namespaces: no network, and no sight of other processes.
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",  # no access to the user's terminal
            *("--cap-drop", "ALL"),
            *("--hostname", "sandbox"),
            "--clearenv",
            *("--setenv", "PATH", search_path),
            *("--setenv", "HOME", "/tmp"),  # noqa: S108 - the sandbox's own
            *("--setenv", "LANG", "C.UTF-8"),
            *("--setenv", "TERM", "dumb"),
            *("--setenv", "UV_OFFLINE", "1"),  # fail at once, instead of after retrying
            # The file system starts out empty.
            *("--ro-bind", "/usr", "/usr"),
            *("--proc", "/proc"),
            *("--dev", "/dev"),
            *("--size", str(self.limits.temporary_bytes), "--tmpfs", "/tmp"),  # noqa: S108
        ]
        for link in map(Path, _SYSTEM_LINKS):
            if link.is_symlink():
                arguments += ["--symlink", str(link.readlink()), str(link)]
            elif link.is_dir():
                arguments += ["--ro-bind", str(link), str(link)]
        for system_file in _SYSTEM_FILES:
            arguments += ["--ro-bind-try", system_file, system_file]
        for program in self._programs.shared:
            arguments += ["--ro-bind-try", str(program), str(program)]
        arguments += ["--bind" if writable else "--ro-bind", root, root]
        for protected in found.protected:
            if protected.name in PROTECTED_NAMES and not (git or self._share_git):
                # Its history can hold secrets, even ones that were never committed.
                kind = "directory" if protected.is_dir() else "file"
                arguments += ["--ro-bind", str(empty / kind), str(protected)]
            else:
                arguments += ["--ro-bind", str(protected), str(protected)]
        # A mount stays with its file, so renaming a parent directory uncovers nothing.
        emptied = [*found.secret_files, *([] if self._share_sensitive else found.sensitive_files)]
        for file in emptied:
            arguments += ["--ro-bind", str(empty / "file"), str(file)]
        for hidden in found.secret_directories:
            arguments += ["--ro-bind", str(empty / "directory"), str(hidden)]
        return [*arguments, "--remount-ro", "/", "--chdir", root, "--", *self.limits.inner]


def find_hidden(workspace: Workspace, *, sensitive: bool = True) -> frozenset[Identity]:
    """What commands can't change: secrets, and what could run outside the sandbox.

    `sensitive` must match the sandbox's `share_sensitive`, inverted. Identified by device and
    inode, so that they're recognized if a directory is renamed.
    """
    return scan(workspace.root).hidden(sensitive=sensitive)


@contextmanager
def _empty() -> Iterator[Path]:
    """Make an empty file and directory, to put in place of secrets."""
    with TemporaryDirectory(prefix="derrick-") as name:
        path = Path(name)
        (path / "file").touch()
        (path / "directory").mkdir()
        yield path


class _Output:
    """Collects output, keeping the start and end if there is too much."""

    def __init__(self, limit: int, on_output: Callable[[str], None]) -> None:
        self._half = limit // 2
        self._on_output = on_output
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._start = ""
        self._end: deque[str] = deque(maxlen=self._half)
        self._total = 0

    def add(self, data: bytes, *, final: bool = False) -> None:
        text = self._decoder.decode(data, final)
        room = self._half - len(self._start)
        if shown := text[:room]:
            self._on_output(shown)
        self._start += shown
        self._end.extend(text[room:])
        self._total += len(text)

    def finish(self) -> tuple[str, bool]:
        self.add(b"", final=True)
        end = "".join(self._end)
        missing = self._total - len(self._start) - len(end)
        if missing:
            return f"{self._start}\n[… {missing} characters removed …]\n{end}", True
        return self._start + end, False
