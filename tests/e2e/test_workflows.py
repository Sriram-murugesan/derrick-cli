"""Whole journeys of real users, through the real program. See TESTING.md for the plan."""

import json
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import keyring
import pytest
import yaml
from derrick_cli.main import REFUSED

from tests.e2e.conftest import CHAT, Derrick, Start, calls, says
from tests.integration.dialects import to_json
from tests.integration.fake_server import FakeServer, Reply

ROOT = Path(__file__).parents[2]
INTERRUPTED = 130


def derrick_run(*arguments: str) -> subprocess.CompletedProcess[str]:
    code = "from derrick_cli.main import main; main()"
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, *arguments], capture_output=True, text=True, timeout=60
    )


def leave(program: Derrick) -> None:
    program.prompt("/exit")
    assert program.exit_code() == 0


def flat(text: str) -> str:
    """Text without the line breaks a terminal adds."""
    return " ".join(text.split())


def config(private_home: Path, values: dict[str, object]) -> Path:
    path = private_home / ".config/derrick/config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(values))
    return path


def keyed(server: FakeServer) -> dict[str, object]:
    """A provider played by the server, whose key comes from TEST_KEY."""
    provider = {
        "type": "openai_compatible",
        "base_url": f"{server.url}/v1",
        "api_key_env": "TEST_KEY",
        "models": {"m": {"tool_calling": True}},
    }
    return {"default_model": {"provider": "fake", "model": "m"}, "providers": {"fake": provider}}


class TestNewUser:
    """Installs Derrick, starts it with nothing set up, sets up OpenRouter, and gets work done."""

    @pytest.mark.usefixtures("sandbox")
    def test_from_nothing_to_a_change(
        self, derrick: Start, server: FakeServer, private_home: Path, project: Path
    ) -> None:
        # Nothing set up: told what to do, nothing done.
        result = derrick_run("run", "-w", str(project), "hi")
        assert result.returncode == 1
        assert "derrick setup" in result.stderr
        assert not server.requests(CHAT)

        # OpenRouter itself can't be used in tests, so it is played by the server.
        config(
            private_home,
            {"providers": {"openrouter": {"type": "openrouter", "base_url": f"{server.url}/v1"}}},
        )
        model = {"id": "lab/coder", "context_length": 32768, "supported_parameters": ["tools"]}
        server.reply("/v1/models", Reply(to_json({"data": [model]})))
        program = derrick("setup")
        program.expect("Number: ")
        program.enter("openrouter")
        program.expect("API key")
        program.enter("sk-or-new-user-key")
        program.expect("accepted the key")
        program.expect("Which model?")
        program.enter("coder")
        program.expect("1. lab/coder")
        program.expect("search: ")
        program.enter("1")
        program.expect("Derrick will use openrouter/lab/coder")
        assert program.exit_code() == 0
        assert keyring.get_password("derrick", "OPENROUTER_API_KEY") == "sk-or-new-user-key"

        assert derrick_run("doctor").returncode == 0

        server.reply(CHAT, calls("write_file", path="README.md", content="# Hi\n"), says("Made it"))
        program = derrick()
        program.prompt("add a readme")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Made it")
        leave(program)
        assert (project / "README.md").read_text() == "# Hi\n"
        request = server.requests(CHAT)[-1]
        assert request.headers["authorization"] == "Bearer sk-or-new-user-key"
        assert request.body["model"] == "lab/coder"


class TestExistingUser:
    """Upgrades from 0.1 and carries on as before."""

    @pytest.fixture
    def old_data(self, private_home: Path, project: Path) -> Path:
        dump = (ROOT / "tests/data/derrick-0.1.sql").read_text()
        path = private_home / ".local/share/derrick/derrick.db"
        path.parent.mkdir(parents=True)
        with sqlite3.connect(path) as database:
            database.executescript(dump.replace("/home/user/project", str(project.resolve())))
        database.close()
        (project / "DERRICK.md").write_text("Use tabs.")  # approved in 0.1
        return path

    def test_everything_is_kept(
        self, derrick: Start, server: FakeServer, settings: Path, old_data: Path, project: Path
    ) -> None:
        settings.write_text(f"# My settings\n{settings.read_text()}")
        before = settings.read_bytes()

        listed = derrick_run("sessions", "list")
        assert listed.returncode == 0
        assert "fix the parser" in listed.stdout

        server.reply(CHAT, says("Hello again"))
        program = derrick("--resume", "s-old-1")
        program.prompt("and now?")
        program.expect("Hello again")
        leave(program)
        sent = [message["content"] for message in server.requests(CHAT)[-1].body["messages"]]
        # The last prompt 0.1 saved got no answer, so isn't shown again, like any failed prompt.
        assert sent[1:] == ["fix the parser", "Fixed it.", "and now?"]
        assert "Use tabs." in sent[0]  # still approved, so still used
        with sqlite3.connect(old_data) as database:
            rows = database.execute("SELECT data FROM messages ORDER BY position").fetchall()
        database.close()
        saved = [json.loads(data)["content"] for (data,) in rows]
        assert saved == ["fix the parser", "Fixed it.", "and add a test", "and now?", "Hello again"]

        assert settings.read_bytes() == before
        with sqlite3.connect(old_data) as database:
            assert database.execute("PRAGMA user_version").fetchone() == (5,)
            assert database.execute("SELECT count(*) FROM plans").fetchone() == (0,)
            assert database.execute("SELECT count(*) FROM plan_steps").fetchone() == (0,)
            assert database.execute("SELECT count(*) FROM plan_attempts").fetchone() == (0,)
        database.close()
        backup = old_data.with_name("derrick.db.1.backup")
        with sqlite3.connect(backup) as copy:
            assert copy.execute("PRAGMA user_version").fetchone() == (1,)
            assert copy.execute("SELECT count(*) FROM messages").fetchone() == (3,)
        copy.close()

    def test_keys_in_the_old_file(self, server: FakeServer, settings: Path, project: Path) -> None:
        values = yaml.safe_load(settings.read_text())
        values["providers"]["fake"]["api_key_env"] = "TEST_KEY"
        settings.write_text(yaml.safe_dump(values))
        (settings.parent / ".env").write_text("TEST_KEY=old-file-key\n")
        server.reply(CHAT, says("Fine"))
        result = derrick_run("run", "-w", str(project), "hi")
        assert result.returncode == 0
        assert "derrick auth migrate" in flat(result.stderr)
        assert server.requests(CHAT)[-1].headers["authorization"] == "Bearer old-file-key"


class TestSecurityConsciousUser:
    """Uses an environment variable, refuses what looks wrong, checks the log, and undoes."""

    @pytest.mark.usefixtures("sandbox")
    def test_refuse_inspect_and_undo(
        self,
        derrick: Start,
        server: FakeServer,
        private_home: Path,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config(private_home, keyed(server))
        monkeypatch.setenv("TEST_KEY", "env-key-123")
        assert "environment variable TEST_KEY" in derrick_run("auth", "status").stdout

        (project / "prod.yaml").write_text("password: correct-horse\n")
        (project / "a.py").write_text("old\n")
        server.reply(
            CHAT,
            calls("read_file", path="prod.yaml"),
            calls("run_command", command="touch ran"),
            calls("edit_file", path="a.py", old_text="old", new_text="new"),
            says("The end"),
        )
        program = derrick()
        program.prompt("tidy up")
        program.expect("may hold passwords")
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("touch ran")
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("Edit(a.py)")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("The end")
        assert (project / "a.py").read_text() == "new\n"
        assert not (project / "ran").exists()

        program.prompt("/undo")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Undone: 1 file")
        leave(program)
        assert (project / "a.py").read_text() == "old\n"

        assert "correct-horse" not in str([r.body for r in server.requests(CHAT)])
        assert {r.headers["authorization"] for r in server.requests(CHAT)} == {"Bearer env-key-123"}
        assert not keyring.get_password("derrick", "TEST_KEY")  # not saved anywhere
        audit = flat(derrick_run("audit").stdout)
        assert "Read(prod.yaml) refused by you" in audit
        assert "Run(touch ran) refused by you" in audit
        assert "Edit(a.py) allowed by you done" in audit


class TestAutomationUser:
    """Runs Derrick from scripts, with keys in the environment."""

    @pytest.fixture
    def setup(
        self, server: FakeServer, private_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Path:
        monkeypatch.setenv("TEST_KEY", "ci-key-456")
        return config(private_home, keyed(server))

    @pytest.mark.usefixtures("setup")
    def test_answer_and_progress_are_apart(self, server: FakeServer, project: Path) -> None:
        server.reply(CHAT, calls("write_file", path="a", content="x"), says("Done"))
        result = derrick_run("run", "-w", str(project), "--yes", "make a file")
        assert (result.returncode, result.stdout) == (0, "Done\n")
        assert "Write(a)" in result.stderr
        assert server.requests(CHAT)[-1].headers["authorization"] == "Bearer ci-key-456"

    @pytest.mark.usefixtures("setup", "sandbox")
    def test_explicit_permission(self, server: FakeServer, project: Path) -> None:
        (project / "a").write_text("x")
        server.reply(CHAT, calls("run_command", command="rm a"), says("Done"))
        result = derrick_run("run", "-w", str(project), "--yes", "clean up")
        assert result.returncode == REFUSED
        assert (project / "a").exists()

        server.reply(CHAT, calls("run_command", command="rm a"), says("Done"))
        result = derrick_run("run", "-w", str(project), "--allow", "run_command", "clean up")
        assert result.returncode == 0
        assert not (project / "a").exists()

    @pytest.mark.parametrize(
        ("problem", "code", "says_"),
        [
            ("no settings", 1, "derrick setup"),
            ("no key", 1, "TEST_KEY"),
            ("key refused", 1, "derrick auth status"),
            ("provider down", 1, "try again later"),
            ("no prompt", 1, "say what to do"),
            ("unknown tool", 1, "--allow can't be"),
            ("unknown option", 2, "No such option"),
        ],
    )
    def test_problems_have_exit_codes(
        self,
        server: FakeServer,
        private_home: Path,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        problem: str,
        code: int,
        says_: str,
    ) -> None:
        settings = config(private_home, keyed(server) | {"retry": {"base_delay_seconds": 0}})
        monkeypatch.setenv("TEST_KEY", "ci-key-456")
        arguments = ["run", "-w", str(project), "hi"]
        match problem:
            case "no settings":
                settings.unlink()
            case "no key":
                monkeypatch.delenv("TEST_KEY")
            case "key refused":
                server.reply(CHAT, Reply(status=401))
            case "provider down":
                server.reply(CHAT, *[Reply(status=503)] * 5)
            case "no prompt":
                arguments[-1] = " "
            case "unknown tool":
                arguments += ["--allow", "everything"]
            case "unknown option":
                arguments += ["--force"]
        result = derrick_run(*arguments)
        assert result.returncode == code
        assert says_ in flat(result.stderr + result.stdout)
        assert result.stdout == "" or code == 2
        assert "Traceback" not in result.stderr

    @pytest.mark.usefixtures("setup")
    def test_interrupted(self, server: FakeServer, project: Path) -> None:
        """Stops at once and cleanly, and Derrick works afterwards."""
        server.reply(CHAT, says("Thinking", then="hang"))
        code = "from derrick_cli.main import main; main()"
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", code, "run", "-w", str(project), "long task"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 30
        while not server.requests(CHAT):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        assert process.wait(30) == INTERRUPTED
        assert b"Traceback" not in process.communicate()[1]
        server.reply(CHAT, says("Fine"))
        assert derrick_run("run", "-w", str(project), "again").returncode == 0


class TestFailureRecovery:
    def test_stream_breaks_before_anything_arrives(
        self, server: FakeServer, settings: Path, project: Path
    ) -> None:
        """Retried by itself."""
        values = yaml.safe_load(settings.read_text()) | {"retry": {"base_delay_seconds": 0}}
        settings.write_text(yaml.safe_dump(values))
        server.reply(CHAT, says(then="drop"), says("Hello"))
        result = derrick_run("run", "-w", str(project), "hi")
        assert (result.returncode, result.stdout) == (0, "Hello\n")
        assert len(server.requests(CHAT)) == 2

    @pytest.mark.usefixtures("settings")
    def test_stream_breaks_partway(self, server: FakeServer, project: Path) -> None:
        """Not retried: part of an answer may have been shown, which a retry could contradict."""
        server.reply(CHAT, says("Hel", then="drop"), says("Hello"))
        result = derrick_run("run", "-w", str(project), "hi")
        assert (result.returncode, result.stdout) == (1, "")
        assert "try again" in flat(result.stderr)
        assert len(server.requests(CHAT)) == 1

    @pytest.mark.usefixtures("settings")
    def test_chat_goes_on_after_a_failure(self, derrick: Start, server: FakeServer) -> None:
        """The conversation is kept, except the prompt that failed, which may be why."""
        server.reply(CHAT, says("Hi"), says("Hel", then="drop"), says("Back"))
        program = derrick()
        program.prompt("hello")
        program.expect("Hi")
        program.prompt("failing question")
        program.expect("Error")
        program.prompt("next question")
        program.expect("Back")
        leave(program)
        sent = [message["content"] for message in server.requests(CHAT)[-1].body["messages"]]
        assert sent[1:] == ["hello", "Hi", "next question"]

    @pytest.mark.usefixtures("settings", "sandbox")
    def test_command_fails_halfway(self, derrick: Start, server: FakeServer, project: Path) -> None:
        """What it changed before failing can still be undone."""
        (project / "a.txt").write_text("old\n")
        server.reply(
            CHAT,
            calls("run_command", command="echo changed > a.txt; exit 3"),
            says("It failed"),
        )
        program = derrick()
        program.prompt("change it")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("It failed")
        assert (project / "a.txt").read_text() == "changed\n"
        program.prompt("/undo")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Undone: 1 file")
        leave(program)
        assert (project / "a.txt").read_text() == "old\n"

    @pytest.mark.usefixtures("settings")
    def test_database_busy_for_a_while(self, private_home: Path) -> None:
        assert derrick_run("sessions", "list").returncode == 0  # makes the database
        path = private_home / ".local/share/derrick/derrick.db"
        holder = sqlite3.connect(path, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        try:
            result = derrick_run("sessions", "list")
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        assert result.returncode == 1
        assert "is busy" in flat(result.stdout)
        assert "Traceback" not in result.stderr
        assert derrick_run("sessions", "list").returncode == 0
        assert path.exists()

    @pytest.mark.usefixtures("settings")
    def test_killed_in_the_middle(self, derrick: Start, server: FakeServer, project: Path) -> None:
        """The conversation so far is kept, and an edit made before it can be undone."""
        (project / "a.py").write_text("old\n")
        server.reply(
            CHAT,
            calls("edit_file", path="a.py", old_text="old", new_text="new"),
            says("Still thinking", then="hang"),
        )
        program = derrick()
        program.prompt("change it")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Still thinking")
        program.kill()
        assert (project / "a.py").read_text() == "new\n"

        server.reply(CHAT, says("Hello again"))
        program = derrick("--continue")
        program.prompt("/undo")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Undone: 1 file")
        program.prompt("where were we?")
        program.expect("Hello again")
        leave(program)
        assert (project / "a.py").read_text() == "old\n"
        sent = [message["content"] for message in server.requests(CHAT)[-1].body["messages"]]
        assert "change it" in sent
