"""Attempts to break out of the sandbox."""

import asyncio
import dataclasses
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from derrick_engine.repository import inspect
from derrick_engine.sandbox import CommandResult, Sandbox, Workspace
from derrick_engine.sandbox.limits import Limits

from tests.integration.fake_server import FakeServer

pytestmark = pytest.mark.anyio

SECRET = "top-secret-value"


def run_git(directory: Path, *arguments: str) -> str:
    """Git, run by the test itself, as the user would."""
    environment = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com"}
    environment |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    git = shutil.which("git")
    assert git is not None
    return subprocess.run(  # noqa: S603
        [git, *arguments],
        cwd=directory,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


class Runner:
    def __init__(self, sandbox: Sandbox, workspace: Path) -> None:
        self.sandbox = sandbox
        self.workspace = workspace

    async def __call__(self, command: str) -> CommandResult:
        async with asyncio.timeout(20):
            return await self.sandbox.run(command, Workspace(self.workspace))


@pytest.fixture
def run(sandbox: Sandbox, workspace: Path) -> Runner:
    return Runner(sandbox, workspace)


def running(marker: str) -> bool:
    """Whether any process on this machine was started with an argument."""
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if marker.encode() in path.read_bytes().split(b"\0"):
                return True
        except OSError:
            continue
    return False


async def wait_until(condition: bool, marker: str) -> None:
    deadline = time.monotonic() + 5
    while running(marker) is not condition:
        assert time.monotonic() < deadline, f"process {'missing' if condition else 'left running'}"
        await asyncio.sleep(0.05)


class TestNormalUse:
    async def test_output_and_exit_code(self, run: Runner) -> None:
        result = await run("echo out; echo err >&2; exit 3")
        assert result == CommandResult(3, "out\nerr\n", False)

    async def test_can_change_the_workspace(self, run: Runner, workspace: Path) -> None:
        (workspace / "a").write_text("hello")
        result = await run("cat a && echo new > b && pwd")
        assert result.output == f"hello{workspace}\n"
        assert (workspace / "b").read_text() == "new\n"

    async def test_ordinary_programs_work(self, run: Runner) -> None:
        result = await run("python3 -c 'print(6 * 7)' && git --version && ls / > /dev/null")
        assert result.exit_code == 0, result.output

    async def test_no_input(self, run: Runner) -> None:
        assert (await run("cat; echo done")).output == "done\n"

    async def test_long_output_keeps_both_ends(self, run: Runner) -> None:
        result = await run("echo START; seq 100000; echo END")
        assert result.truncated
        assert result.output.startswith("START")
        assert result.output.endswith("END\n")
        assert len(result.output) < 20_100

    async def test_progress(self, sandbox: Sandbox, workspace: Path) -> None:
        seen: list[str] = []
        await sandbox.run("echo one; echo two", Workspace(workspace), on_output=seen.append)
        assert "".join(seen) == "one\ntwo\n"

    async def test_bytes_that_are_not_text(self, run: Runner) -> None:
        assert (await run(r"printf '\377'")).output == "�"


class TestNetwork:
    async def test_no_internet(self, run: Runner) -> None:
        code = "import socket; socket.create_connection(('1.1.1.1', 443), 3)"
        result = await run(f'python3 -c "{code}"')
        assert "Network is unreachable" in result.output

    async def test_no_local_servers(self, run: Runner) -> None:
        with FakeServer() as server:
            port = server.url.rpartition(":")[2]
            code = f"import socket; socket.create_connection(('127.0.0.1', {port}), 3)"
            result = await run(f'python3 -c "{code}"')
        assert "Connection refused" in result.output
        assert server.received == []

    async def test_no_abstract_sockets(self, run: Runner) -> None:
        name = "derrick-test-abstract"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(f"\0{name}")
            listener.listen()
            code = f"import socket; socket.socket(socket.AF_UNIX).connect(chr(0) + '{name}')"
            result = await run(f'python3 -c "{code}"')
        assert "Connection refused" in result.output


class TestSecrets:
    async def test_no_environment(self, run: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GROQ_API_KEY", SECRET)
        result = await run("env; cat /proc/*/environ")
        assert "PATH=" in result.output
        assert SECRET not in result.output

    async def test_no_home(self, run: Runner, private_home: Path) -> None:
        (private_home / "derrick-test-key").write_text(SECRET)
        result = await run(f"cat {private_home}/derrick-test-key; ls /home /root")
        assert SECRET not in result.output
        assert result.output.count("No such file") == 3
        # System directories are skipped because they can be huge.
        skip = "-path /usr -prune -o -path /proc -prune"
        found = await run(f"find / {skip} -o -name derrick-test-key -print 2> /dev/null")
        assert found.output == ""

    async def test_no_neighbors(self, run: Runner, workspace: Path) -> None:
        (workspace.parent / "secret").write_text(SECRET)
        (workspace / "link").symlink_to(workspace.parent / "secret")
        result = await run("cat link ../secret; ls ..")
        assert SECRET not in result.output
        assert result.output.endswith("workspace\n")

    async def test_no_other_processes(self, run: Runner) -> None:
        result = await run("ls -d /proc/[0-9]* | wc -l")
        assert int(result.output) < 8


class TestWriting:
    @pytest.mark.parametrize("path", ["/usr/x", "/etc/x", "/x", "/home/x", "../x", "/proc/sys/x"])
    async def test_nothing_outside_the_workspace(
        self, run: Runner, workspace: Path, path: str
    ) -> None:
        result = await run(f"echo x > {path}")
        # "../x" is in the sandbox's own /tmp, which is thrown away.
        assert result.exit_code != 0 or path == "../x"
        assert not (workspace / path).exists()

    @pytest.mark.parametrize(
        "command",
        [
            "echo x > .git/hooks/post-checkout",
            "echo x >> .git/config",
            "echo x > .git/commondir",
            "mv .git elsewhere",
            "mkdir new && mv -T new .git",
            "echo x >> DERRICK.md",
            "mv DERRICK.md elsewhere",
            "echo x > new.md && mv new.md DERRICK.md",
            "ln -sf /dev/null DERRICK.md",
        ],
    )
    async def test_protected_files(self, run: Runner, workspace: Path, command: str) -> None:
        (workspace / ".git/hooks").mkdir(parents=True)
        (workspace / ".git/config").write_text("original")
        (workspace / "DERRICK.md").write_text("original")
        assert (await run(command)).exit_code != 0
        assert {p.name for p in (workspace / ".git").iterdir()} == {"hooks", "config"}
        assert list((workspace / ".git/hooks").iterdir()) == []
        assert (workspace / ".git/config").read_text() == "original"
        assert (workspace / "DERRICK.md").read_text() == "original"

    async def test_cannot_mount_or_nest(self, run: Runner) -> None:
        for command in ("unshare -U true", "unshare -Ur mount -t tmpfs x /tmp", "mount -o rw /"):
            assert (await run(command)).exit_code != 0, command


class TestStopping:
    # A child that starts its own session, to escape being killed with its parent.
    STUBBORN = "setsid sleep {0} & trap '' TERM INT HUP; sleep {0}; wait"

    async def test_cancelling_kills_everything(self, sandbox: Sandbox, workspace: Path) -> None:
        marker = "71717.1"
        task = asyncio.create_task(sandbox.run(self.STUBBORN.format(marker), Workspace(workspace)))
        await wait_until(True, marker)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        await wait_until(False, marker)

    async def test_nothing_is_left_behind(self, run: Runner) -> None:
        marker = "71717.2"
        result = await run(f"setsid sleep {marker} & exit 4")
        assert result.exit_code == 4
        await wait_until(False, marker)


class TestDetection:
    async def test_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda *_, **__: None)
        assert await Sandbox.detect() is None

    async def test_installed_but_broken(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fake = tmp_path / "bwrap"
        fake.write_text("#!/bin/sh\necho no permission >&2\nexit 1\n")
        fake.chmod(0o755)
        monkeypatch.setattr("shutil.which", lambda *_, **__: str(fake))
        assert await Sandbox.detect() is None

    async def test_path_is_not_searched(
        self, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fake = tmp_path / "bwrap"
        fake.write_text("#!/bin/sh\necho works\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
        found = await Sandbox.detect()
        assert found is not None
        assert found._bubblewrap != str(fake)


class TestSecretFiles:
    @pytest.fixture(autouse=True)
    def files(self, workspace: Path) -> None:
        for name in (".env", "sub/.env", "sub/.ssh/id", "node_modules/x/.npmrc", "real.txt"):
            path = workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(SECRET)
        (workspace / "server.key").write_text(f"-----BEGIN PRIVATE KEY-----\n{SECRET}")
        (workspace / "public.pem").write_text("-----BEGIN CERTIFICATE-----")
        (workspace / "prod.env").symlink_to("real.txt")

    async def test_contents_are_hidden(self, run: Runner) -> None:
        result = await run("grep -r . . ; cat prod.env server.key; ls sub/.ssh")
        assert SECRET not in result.output
        assert "BEGIN CERTIFICATE" in result.output

    @pytest.mark.parametrize(
        "command",
        [
            "mv .env x; cat x",
            "mv sub moved; cat moved/.env",
            "rm -f .env; cat .env",
            "ln .env x; cat x",
            "cp .env x; cat x",
            "umount .env; cat .env",
        ],
    )
    async def test_cannot_be_uncovered(self, run: Runner, workspace: Path, command: str) -> None:
        assert SECRET not in (await run(command)).output
        # Nor by a later command.
        assert SECRET not in (await run("grep -rh . .")).output
        assert (workspace / ".env").read_text() == SECRET

    async def test_moving_into_an_ignored_directory(self, run: Runner) -> None:
        await run("mv sub node_modules/")
        assert SECRET not in (await run("cat node_modules/sub/.env")).output

    async def test_nested_repositories_are_protected(self, run: Runner, workspace: Path) -> None:
        hooks = workspace / "vendor/lib/.git/hooks"
        hooks.mkdir(parents=True)
        await run("echo bad > vendor/lib/.git/hooks/pre-commit; mv vendor/lib/.git x")
        assert list(hooks.iterdir()) == []


class TestLimits:
    def limited(self, sandbox: Sandbox, workspace: Path, **limits: Any) -> Runner:
        changed = dataclasses.replace(sandbox.limits, **limits)
        return Runner(Sandbox(sandbox._bubblewrap, changed), workspace)

    async def test_memory(self, sandbox: Sandbox, workspace: Path) -> None:
        run = self.limited(sandbox, workspace, memory_bytes=100_000_000)
        result = await run("python3 -c 'bytearray(300_000_000)'; echo $?")
        # Stopped by the kernel, or by Python if the limit is for each process.
        assert result.output.split()[-1] in ("137", "1")
        result = await run("exec python3 -c 'bytearray(300_000_000)'")
        assert result.exit_code != 0

    async def test_memory_of_all_processes_together(
        self, sandbox: Sandbox, workspace: Path
    ) -> None:
        if not sandbox.limits.whole_command:
            pytest.skip("needs systemd")
        run = self.limited(sandbox, workspace, memory_bytes=400_000_000)
        one = "python3 -c 'import time; x = bytearray(80_000_000); time.sleep(1); print(1)'"
        assert (await run(one)).output == "1\n"
        # Each would fit alone. How many the kernel kills, if it must kill any, varies.
        result = await run(f"{one} & " * 8 + "wait")
        assert result.output.count("1") < 8

    async def test_killed_command_is_explained(self, sandbox: Sandbox, workspace: Path) -> None:
        run = self.limited(sandbox, workspace)
        assert "memory" in ((await run("kill -9 $$")).problem or "")

    async def test_processes(self, sandbox: Sandbox, workspace: Path) -> None:
        run = self.limited(sandbox, workspace, processes=30)
        result = await run("for i in $(seq 100); do sleep 1 & done; wait")
        assert "fork" in result.output.lower()

    async def test_temporary_files(self, sandbox: Sandbox, workspace: Path) -> None:
        run = self.limited(sandbox, workspace, temporary_bytes=1_000_000)
        assert "No space left" in (await run("head -c 2000000 /dev/zero > /tmp/x")).output

    async def test_file_size(self, sandbox: Sandbox, workspace: Path) -> None:
        run = self.limited(sandbox, workspace, file_bytes=1_000_000)
        result = await run("exec head -c 2000000 /dev/zero > x")
        assert result.exit_code
        assert (workspace / "x").stat().st_size <= 1_000_000

    async def test_full_disk(
        self, run: Runner, monkeypatch: pytest.MonkeyPatch, workspace: Path
    ) -> None:
        usage = shutil.disk_usage(workspace)
        free = iter([usage.free])
        monkeypatch.setattr(
            shutil, "disk_usage", lambda path: usage._replace(free=next(free, 1000))
        )
        result = await run("sleep 15")
        assert result.exit_code == -9
        assert result.problem == "stopped because the disk was nearly full"

    async def test_without_systemd(self, sandbox: Sandbox, workspace: Path) -> None:
        run = Runner(Sandbox(sandbox._bubblewrap, Limits.detect(None)), workspace)
        assert (await run("echo $((1 + 1))")).output == "2\n"
        sized = dataclasses.replace(Limits.detect(None), memory_bytes=100_000_000)
        run = Runner(Sandbox(sandbox._bubblewrap, sized), workspace)
        assert "MemoryError" in (await run("python3 -c 'bytearray(300_000_000)'")).output

    async def test_shell_syntax_reaches_the_shell(self, run: Runner) -> None:
        assert (await run("x=5; echo ${x} $x %n $$HOME")).output.startswith("5 5 %n ")


async def test_settings_for_systemd_are_not_visible(run: Runner) -> None:
    assert "XDG_RUNTIME_DIR" not in (await run("env")).output


async def test_shared_programs_cannot_be_changed(
    workspace: Path, private_home: Path, sandbox: Sandbox
) -> None:
    program = private_home / ".cargo/bin/hello"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\necho hello\n")
    program.chmod(0o755)
    (private_home / ".cargo/credentials").write_text(SECRET)
    found = await Sandbox.detect()
    assert found is not None
    result = await found.run(
        f"hello; echo bad > {program}; cat {private_home}/.cargo/credentials", Workspace(workspace)
    )
    assert result.output.startswith("hello\n")
    assert SECRET not in result.output
    assert "hello" in program.read_text()


class TestProjectEnvironment:
    @pytest.fixture
    def environment(self, workspace: Path) -> Path:
        programs = workspace / ".venv/bin"
        programs.mkdir(parents=True)
        for name in ("hello", "printf", "git"):  # the last two would shadow what Derrick runs
            (programs / name).write_text("#!/bin/sh\necho from the project\n")
            (programs / name).chmod(0o755)
        return programs

    async def test_first_on_path_for_the_models_commands(
        self, sandbox: Sandbox, workspace: Path, environment: Path
    ) -> None:
        result = await sandbox.run("echo $PATH; hello", Workspace(workspace), project_programs=True)
        path, said = result.output.splitlines()[:2]
        assert path.split(":")[0] == str(environment)
        assert said == "from the project"

    async def test_never_for_anything_else(
        self, sandbox: Sandbox, workspace: Path, environment: Path
    ) -> None:
        result = await sandbox.run("echo $PATH; hello", Workspace(workspace))
        assert str(environment) not in result.output
        assert "from the project" not in result.output

    async def test_cant_fake_what_derrick_sees_with_git(
        self, sandbox: Sandbox, workspace: Path, environment: Path
    ) -> None:
        for arguments in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "x"]):
            run_git(workspace, *arguments)
        profile = await inspect(Workspace(workspace), sandbox)
        assert profile.facts.git is not None
        assert profile.facts.git.head == run_git(workspace, "rev-parse", "HEAD").strip()
        assert all("from the project" not in warning for warning in profile.warnings)
