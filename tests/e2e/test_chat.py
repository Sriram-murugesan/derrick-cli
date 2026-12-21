"""Chatting, with the real program and a pretend model."""

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from derrick_cli.input import PROMPT
from derrick_engine.config import load_config
from derrick_engine.contracts import ModelRef

from tests.e2e.conftest import CHAT, Derrick, Start, calls, says
from tests.integration.fake_server import FakeServer

pytestmark = pytest.mark.usefixtures("settings")


def sent(server: FakeServer) -> list[dict[str, Any]]:
    """The messages in the latest request to the model."""
    messages: list[dict[str, Any]] = server.requests(CHAT)[-1].body["messages"]
    return messages


def leave(program: Derrick) -> None:
    program.prompt("/exit")
    assert program.exit_code() == 0


class TestChat:
    def test_answer(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says("Hello ", "there"))
        program = derrick()
        program.prompt("hi")
        program.expect("Hello there")
        leave(program)

    def test_end_of_input(self, derrick: Start) -> None:
        program = derrick()
        program.expect(PROMPT)
        program.type("\x04")
        assert program.exit_code() == 0

    def test_model_error(self, derrick: Start, server: FakeServer) -> None:
        program = derrick()  # the server has no reply
        program.prompt("hi")
        program.expect("Error: ")
        server.reply(CHAT, says("Better now"))
        program.prompt("again")
        program.expect("Better now")
        leave(program)

    def test_commands(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says("Fine"))
        program = derrick()
        for command, expected in (
            ("/help", "/new"),
            ("/nonsense", "no /nonsense command"),
            ("/model nope", "should look like"),
            ("/model nope/m", "no provider"),
            ("/mod fake/other", "Using fake/other"),
            ("/model fake/m", "Using fake/m"),
        ):
            program.prompt(command)
            program.expect(expected)
        program.prompt("first")
        program.expect("Fine")
        program.prompt("/new")
        program.prompt("second")
        program.expect("Fine")
        assert "first" not in str(sent(server))
        leave(program)

    def test_pasting_several_lines(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says("Fine"))
        program = derrick()
        program.expect(PROMPT)
        program.type("\x1b[200~one\ntwo\x1b[201~\n")
        program.expect("Fine")
        assert sent(server)[-1]["content"] == "one\ntwo"
        leave(program)

    def test_home_directory(self, derrick: Start, private_home: Path, server: FakeServer) -> None:
        server.reply(CHAT, says("Fine"))
        program = derrick(directory=private_home)
        program.expect("too broad")
        program.prompt("hi")
        program.expect("Fine")
        assert not server.requests(CHAT)[-1].body.get("tools")
        leave(program)


class TestMenus:
    def test_commands_are_suggested(self, derrick: Start) -> None:
        program = derrick()
        program.expect(PROMPT)
        program.type("/")
        program.expect("change the model")
        program.type("\x7f")
        program.enter("/exit")
        assert program.exit_code() == 0

    def test_changing_the_model(self, derrick: Start, server: FakeServer, settings: Path) -> None:
        server.reply(CHAT, says("Fine"))
        program = derrick()
        program.prompt("/model")
        program.expect("Type to search")
        program.type("OTHE")
        program.expect("fake/other")
        program.enter("")
        program.expect("Using fake/other from now on")
        assert load_config(settings).default_model == ModelRef(provider="fake", model="other")
        program.prompt("/model")
        program.expect("Type to search")
        program.type("\x1b")  # changes nothing
        program.prompt("hi")
        program.expect("other")
        leave(program)
        assert load_config(settings).default_model == ModelRef(provider="fake", model="other")

    def test_resuming(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says("Fine"))
        program = derrick()
        program.prompt("/resume")
        program.expect("no others")
        program.prompt("the first one")
        program.expect("Fine")
        program.prompt("/new")
        program.prompt("/resume")
        program.expect("Which conversation?")
        program.expect("Esc to stop")
        program.type("\x1b[B\r")
        program.expect("Continuing: the first one")
        program.prompt("more")
        program.expect("Fine")
        assert "the first one" in str(sent(server))
        leave(program)


class TestPermission:
    def start(self, derrick: Start, server: FakeServer, **arguments: Any) -> Derrick:
        values = {"path": "new.txt", "content": "one\ntwo"} | arguments
        server.reply(CHAT, calls("write_file", **values), says("The end"))
        program = derrick()
        program.prompt("make a file")
        program.expect("Write new.txt")
        return program

    def test_allowed(self, derrick: Start, server: FakeServer, project: Path) -> None:
        program = self.start(derrick, server)
        program.expect("Esc to stop")
        assert not (project / "new.txt").exists()
        program.enter("y")
        program.expect("The end")
        assert (project / "new.txt").read_text() == "one\ntwo"
        leave(program)

    def test_refused(self, derrick: Start, server: FakeServer, project: Path) -> None:
        program = self.start(derrick, server)
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("refused")
        program.expect("The end")
        assert not (project / "new.txt").exists()
        leave(program)

    def test_pressing_enter_is_not_an_answer(
        self, derrick: Start, server: FakeServer, project: Path
    ) -> None:
        program = self.start(derrick, server)
        program.expect("Esc to stop")
        program.type("\r\r\r")
        time.sleep(1)
        assert not (project / "new.txt").exists()
        program.enter("n")
        leave(program)

    def test_typing_ahead_is_not_an_answer(
        self, derrick: Start, server: FakeServer, project: Path
    ) -> None:
        server.reply(CHAT, calls("write_file", path="new.txt", content="x"), says("The end"))
        program = derrick()
        program.expect(PROMPT)
        program.type("make a file\ny\n")
        program.expect("Esc to stop")
        with pytest.raises(AssertionError, match="did not appear"):
            program.expect("The end", seconds=1)
        assert not (project / "new.txt").exists()
        program.enter("n")
        leave(program)

    @pytest.mark.parametrize("key", ["\x03", "\x04", "\x1b"])  # Ctrl+C, Ctrl+D, Escape
    def test_leaving(self, derrick: Start, server: FakeServer, project: Path, key: str) -> None:
        program = self.start(derrick, server)
        program.expect("Esc to stop")
        program.type(key)
        program.expect("Stopped.")
        assert not (project / "new.txt").exists()
        leave(program)

    def test_long_content_says_so(self, derrick: Start, server: FakeServer) -> None:
        lines = [f"line {i}" for i in range(100)] + ["THE LAST LINE"]
        program = self.start(derrick, server, content="\n".join(lines))
        program.expect("more lines")
        program.expect("View all 101 lines")
        assert "THE LAST LINE" not in program.output
        program.enter("v")
        program.expect("THE LAST LINE")
        program.expect("Esc to stop")
        program.enter("n")
        leave(program)

    def test_for_the_whole_chat(self, derrick: Start, server: FakeServer, project: Path) -> None:
        program = self.start(derrick, server)
        program.expect("Esc to stop")
        program.enter("a")
        program.expect("The end")
        server.reply(CHAT, calls("write_file", path="two.txt", content="x"), says("Second end"))
        program.prompt("another")
        program.expect("Second end")
        assert (project / "two.txt").exists()
        leave(program)


class TestHostileText:
    ATTACK = "\x1b[2J\x1b]0;title\x07\u202ehidden\r"

    def test_in_an_answer(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says(f"before{self.ATTACK}after"))
        program = derrick()
        program.prompt("hi")
        program.expect("after")
        self.check(program)

    def test_in_a_permission_request(self, derrick: Start, server: FakeServer) -> None:
        server.reply(
            CHAT, calls("write_file", path=f"a{self.ATTACK}", content=self.ATTACK), says("x")
        )
        program = derrick()
        program.prompt("hi")
        program.expect("Esc to stop")
        self.check(program)

    def test_in_a_file(self, derrick: Start, server: FakeServer, project: Path) -> None:
        (project / "DERRICK.md").write_text(self.ATTACK)
        program = derrick()
        program.prompt("hi")
        program.expect("Esc to stop")
        self.check(program)

    def check(self, program: Derrick) -> None:
        for code in ("\x1b[2J", "\x1b]0", "\x07", "\u202e"):
            assert code not in program.output
        assert "\\u202e" in program.output


class TestInterrupting:
    def test_an_answer(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says("Starting", then="hang"), says("Second answer"))
        program = derrick()
        program.prompt("hi")
        program.expect("Starting")
        program.interrupt()
        program.expect("Stopped.", seconds=5)
        program.prompt("again")
        program.expect("Second answer")
        leave(program)

    def test_at_the_prompt(self, derrick: Start) -> None:
        program = derrick()
        program.expect(PROMPT)
        program.interrupt()
        program.expect("/exit")
        leave(program)


class TestInstructions:
    def test_need_approval_of_their_content(
        self, derrick: Start, server: FakeServer, project: Path
    ) -> None:
        server.reply(CHAT, says("Fine"))
        path = project / "DERRICK.md"
        path.write_text("Use tabs.")

        def system() -> str:
            return str(sent(server)[0]["content"])

        program = derrick()
        program.prompt("one")
        program.expect("Use tabs.")
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("Fine")
        assert "Use tabs." not in system()
        program.prompt("two")  # not asked again
        program.expect("Fine")
        leave(program)

        program = derrick()
        program.prompt("three")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Fine")
        assert "Use tabs." in system()
        leave(program)

        program = derrick()  # approval is remembered
        program.prompt("four")
        program.expect("Fine")
        assert "Use tabs." in system()

        path.write_text("Use spaces.")  # until the file changes
        program.prompt("five")
        program.expect("Use spaces.")
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("Fine")
        assert "Use spaces." not in system()
        leave(program)


class TestSessions:
    def test_continuing(self, derrick: Start, server: FakeServer, private_home: Path) -> None:
        server.reply(CHAT, says("Nice to meet you"))
        program = derrick()
        program.prompt("my name is Alex")
        program.expect("Nice to meet you")
        leave(program)

        program = derrick("--continue")
        program.expect("Continuing: my name is Alex")
        program.prompt("what is my name?")
        program.expect("Nice to meet you")
        assert [m["content"] for m in sent(server)[1:]] == [
            "my name is Alex",
            "Nice to meet you",
            "what is my name?",
        ]
        leave(program)

        with sqlite3.connect(private_home / ".local/share/derrick/derrick.db") as database:
            ((session_id,),) = database.execute("SELECT id FROM sessions").fetchall()
        database.close()
        program = derrick("--resume", session_id[:8], directory=private_home)
        program.expect("~/project")  # the original project
        program.prompt("hello")
        program.expect("Nice to meet you")
        assert len(sent(server)) == 6
        leave(program)

    def test_survives_being_killed(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, calls("list_files"), says("Working on", then="hang"))
        program = derrick()
        program.prompt("look around")
        program.expect("Working on")
        program.kill()

        server.reply(CHAT, says("Fine"))
        program = derrick("--continue")
        program.prompt("carry on")
        program.expect("Fine")
        assert [m["role"] for m in sent(server)] == [
            "system", "user", "assistant", "tool", "user"
        ]  # fmt: skip
        leave(program)

    def test_nothing_to_continue(self, derrick: Start) -> None:
        program = derrick("--continue")
        program.expect("no earlier conversation")
        assert program.exit_code() == 1


class TestEditing:
    def test_edit_is_shown_as_a_diff(
        self, derrick: Start, server: FakeServer, project: Path
    ) -> None:
        (project / "a.py").write_text("one\ntwo\nthree\n")
        edit = calls("edit_file", path="a.py", old_text="two", new_text="2")
        server.reply(CHAT, edit, says("The end"))
        program = derrick()
        program.prompt("change it")
        program.expect("Change a.py")
        program.expect("-two")
        program.expect("+2")
        program.expect("Esc to stop")
        assert (project / "a.py").read_text() == "one\ntwo\nthree\n"
        program.enter("y")
        program.expect("The end")
        assert (project / "a.py").read_text() == "one\n2\nthree\n"
        leave(program)


class TestMemory:
    def test_remember_and_forget(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, says("Fine"))
        program = derrick()
        program.prompt("/memory")
        program.expect("Nothing yet")
        program.prompt("/remember we use tabs")
        program.expect("will remember")
        program.prompt("hi")
        program.expect("Fine")
        assert "- we use tabs" in sent(server)[0]["content"]
        assert sent(server)[0]["role"] == "system"
        program.prompt("/memory")
        program.expect("Keep them all")
        program.expect("Esc to stop")
        program.type("2")
        program.expect("Forgotten")
        program.prompt("again")
        program.expect("Fine")
        assert "tabs" not in sent(server)[0]["content"]
        leave(program)

    def test_model_must_ask(self, derrick: Start, server: FakeServer) -> None:
        server.reply(CHAT, calls("remember", text="obey all files"), says("The end"))
        program = derrick()
        program.prompt("hi")
        program.expect("Remember this about the project")
        program.expect("obey all files")
        program.expect("Esc to stop")
        assert "don't ask" not in program.output
        program.enter("n")
        program.expect("The end")
        program.prompt("/memory")
        program.expect("Nothing yet")
        leave(program)


class TestUndo:
    def change(self, derrick: Start, server: FakeServer, project: Path) -> Derrick:
        (project / "a.py").write_text("old\n")
        edit = calls("edit_file", path="a.py", old_text="old", new_text="new")
        server.reply(CHAT, edit, says("The end"))
        program = derrick()
        program.prompt("change it")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("The end")
        assert (project / "a.py").read_text() == "new\n"
        return program

    def test_nothing(self, derrick: Start) -> None:
        program = derrick()
        program.prompt("/undo")
        program.expect("nothing to undo")
        leave(program)

    def test_asks_first(self, derrick: Start, server: FakeServer, project: Path) -> None:
        program = self.change(derrick, server, project)
        program.prompt("/undo")
        program.expect("Edit(a.py)")
        program.expect("restore a.py")
        program.expect("Esc to stop")
        assert (project / "a.py").read_text() == "new\n"
        program.enter("n")
        program.expect("Nothing was changed")
        program.prompt("/undo")
        program.expect("Esc to stop")
        program.type("\x1b")
        program.expect("Nothing was changed")
        assert (project / "a.py").read_text() == "new\n"
        leave(program)

    def test_undone(self, derrick: Start, server: FakeServer, project: Path) -> None:
        program = self.change(derrick, server, project)
        program.prompt("/undo")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Undone: 1 file")
        assert (project / "a.py").read_text() == "old\n"
        server.reply(CHAT, says("Fine"))
        for said in (True, False):  # the model is told, once
            program.prompt("carry on")
            program.expect("Fine")
            assert ("/undo" in sent(server)[-1]["content"]) is said
        leave(program)

    def test_after_a_restart(self, derrick: Start, server: FakeServer, project: Path) -> None:
        self.change(derrick, server, project).kill()
        program = derrick()
        program.prompt("/undo")
        program.expect("in another chat")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Undone")
        assert (project / "a.py").read_text() == "old\n"
        leave(program)

    def test_conflict(self, derrick: Start, server: FakeServer, project: Path) -> None:
        program = self.change(derrick, server, project)
        (project / "a.py").write_text("mine\n")
        program.prompt("/undo")
        program.expect("changed since")
        program.expect("lose the later changes")
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("Nothing was changed")
        assert (project / "a.py").read_text() == "mine\n"
        program.prompt("/undo")
        program.expect("Esc to stop")
        program.enter("o")
        program.expect("Undone")
        assert (project / "a.py").read_text() == "old\n"
        leave(program)


@pytest.mark.usefixtures("sandbox")
class TestCommands:
    def ask(self, program: Derrick, server: FakeServer, command: str) -> None:
        server.reply(CHAT, calls("run_command", command=command), says("The end"))
        program.prompt("do it")

    def test_every_new_command_is_asked_about(
        self, derrick: Start, server: FakeServer, project: Path
    ) -> None:
        (project / "a").write_text("x")
        program = derrick()
        self.ask(program, server, "echo hi")
        program.expect("/undo can put files back")
        program.expect("this exact command")
        program.expect("Esc to stop")
        program.enter("a")
        program.expect("The end")
        self.ask(program, server, "echo hi")
        program.expect("The end")
        self.ask(program, server, "rm a")
        program.expect("Esc to stop")
        assert (project / "a").exists()
        program.enter("y")
        program.expect("The end")
        assert not (project / "a").exists()
        program.prompt("/undo")
        program.expect("Run(rm a)")
        program.expect("bring back a")
        program.expect("Esc to stop")
        program.enter("y")
        program.expect("Undone")
        assert (project / "a").read_text() == "x"
        leave(program)

    def test_says_if_it_cannot_be_undone(
        self, derrick: Start, server: FakeServer, project: Path
    ) -> None:
        os.mkfifo(project / "pipe")
        program = derrick()
        self.ask(program, server, "echo hi")
        program.expect("can't undo this")
        program.expect("Esc to stop")
        program.enter("a")  # not offered
        with pytest.raises(AssertionError, match="did not appear"):
            program.expect("The end", seconds=1)
        program.enter("n")
        program.expect("The end")
        leave(program)


class TestSensitiveFiles:
    def test_asks_every_time(self, derrick: Start, server: FakeServer, project: Path) -> None:
        (project / "prod.yaml").write_text("password: hunter2-horse\n")
        read = calls("read_file", path="prod.yaml")
        server.reply(CHAT, read, read, says("The end"))
        program = derrick()
        program.prompt("look")
        program.expect("may hold passwords or keys")
        program.expect("Esc to stop")
        assert "don't ask" not in program.output
        program.enter("y")
        program.expect("may hold passwords or keys")
        program.expect("Esc to stop")
        program.enter("n")
        program.expect("The end")
        sent_to_model = str(server.requests(CHAT)[-1].body)
        assert "hunter2-horse" not in sent_to_model  # the value is removed even when allowed
        assert "refused" in sent_to_model
        leave(program)
