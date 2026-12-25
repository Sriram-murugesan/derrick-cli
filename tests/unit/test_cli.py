import ast
import io
import json
import os
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import pytest
from derrick_cli import auth, main, planning, start
from derrick_cli.logo import logo
from derrick_cli.markdown import MarkdownStream, SafeMarkdown
from derrick_cli.models import UsageError, parse_model
from derrick_cli.permission import _describe, summarize
from derrick_cli.plan_view import plans_table, show_plan, summary
from derrick_cli.start import unsupported
from derrick_cli.terminal import Terminal
from derrick_cli.text import clean, trying_again, waiting
from derrick_engine.config import Config
from derrick_engine.contracts import (
    AgentEvent,
    GitBaseline,
    ModelCallFailed,
    ModelCallWaiting,
    ModelRef,
    Plan,
    PlanStatus,
    ProviderErrorKind,
    TaskCompleted,
    TaskPurpose,
    TaskStarted,
    ToolCall,
    ToolCallRequested,
)
from derrick_engine.storage import data_dir
from rich.console import Console, RenderableType
from rich.text import Text

from tests.unit.test_architecture import imported_names
from tests.unit.test_plans import NOW, draft, make_plan, step

SOURCE = Path(__file__).parents[2] / "packages/cli/src/derrick_cli"
# Not `execution`, `providers`, `tools` or `permissions`: the CLI only sends commands and
# shows events, so that the engine's rules can't be avoided. `host` puts the rest together.
MAY_IMPORT = {
    "config",
    "contracts",
    "host",
    "instructions",
    "memory",
    "planning",
    "plans",
    "runs",
    "runtime",
    "sandbox",
    "sessions",
    "storage",
}


def test_cli_contains_no_agent_logic() -> None:
    files = list(SOURCE.rglob("*.py"))
    assert files
    for path in files:
        source = path.read_text()
        modules = [n.split(".") for n in imported_names(source, "derrick_cli")]
        used = {parts[1] for parts in modules if parts[0] == "derrick_engine"}
        assert used <= MAY_IMPORT, path
        assert all(len(parts) == 2 for parts in modules if parts[0] == "derrick_engine"), path
        names = {node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name)}
        assert "AgentRuntime" not in names, path


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("plain\ttext\n", "plain\ttext\n"),
        ("naïve 日本語 👩\u200d💻 a\u00a0b", "naïve 日本語 👩\u200d💻 a\u00a0b"),
        ("windows\r\n", "windows\n"),
        ("a\rb", "a\\u000db"),
        ("\x1b[31m", "\\u001b[31m"),
        ("\u202e\u200b", "\\u202e\\u200b"),
        ("\x9b", "\\u009b"),
    ],
)
def test_clean(text: str, shown: str) -> None:
    assert clean(text) == shown


class TestTryingAgain:
    @staticmethod
    def failed(message: str, kind: ProviderErrorKind | None) -> ModelCallFailed:
        return ModelCallFailed(
            task_id="t", sequence=0, iteration=1, message=message, will_retry=True, kind=kind
        )

    @staticmethod
    def waiting(seconds: float, reason: ProviderErrorKind) -> ModelCallWaiting:
        return ModelCallWaiting(
            task_id="t",
            sequence=0,
            iteration=1,
            seconds=seconds,
            attempt=2,
            max_attempts=5,
            reason=reason,
        )

    def test_the_reason_is_said(self) -> None:
        event = self.failed("groq: tool call arguments were not valid JSON.", None)
        assert trying_again(event) == (
            "The model's answer was unusable: groq: tool call arguments were not valid JSON. "
            "Trying again…"
        )

    def test_a_long_reason_is_cut_short(self) -> None:
        said = trying_again(self.failed("x" * 1000, ProviderErrorKind.INVALID_RESPONSE))
        assert len(said) < 300
        assert "x…. Trying again…" in said

    def test_too_much_isnt_called_unusable(self) -> None:
        said = trying_again(self.failed("groq: too long", ProviderErrorKind.CONTEXT_TOO_LONG))
        assert said == "That was too much for the model (groq: too long). Trying again with less…"

    @pytest.mark.parametrize(
        ("seconds", "reason", "said"),
        [
            (7.2, ProviderErrorKind.RATE_LIMITED, "Waiting 8s for the provider's rate limit…"),
            (0.01, ProviderErrorKind.RATE_LIMITED, "Waiting 1s for the provider's rate limit…"),
            (
                3,
                ProviderErrorKind.UNAVAILABLE,
                "The provider didn't answer. Waiting 3s to try again (attempt 2/5)…",
            ),
        ],
    )
    def test_waiting_is_said(self, seconds: float, reason: ProviderErrorKind, said: str) -> None:
        assert waiting(self.waiting(seconds, reason)) == said

    def test_rate_limit_waits_dont_count_attempts(self) -> None:
        """They don't use up attempts, so "attempt 7/5" would only mislead."""
        event = self.waiting(5, ProviderErrorKind.RATE_LIMITED).model_copy(update={"attempt": 7})
        assert "attempt" not in waiting(event)


def test_model_names_can_contain_slashes() -> None:
    assert parse_model("groq/a/b:c", Config()) == ModelRef(provider="groq", model="a/b:c")


@pytest.mark.parametrize("text", ["", "groq", "groq/", "/m", "nope/m"])
def test_bad_model_names(text: str) -> None:
    with pytest.raises(UsageError):
        parse_model(text, Config())


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ('{"command": "ls"}', "t(ls)"),
        ('{"command": "a\\nb"}', "t(a↵ b)"),
        ('{"command": "' + "x" * 100 + '"}', "t(" + "x" * 80 + "…)"),
        ("{}", "t"),
        ("nonsense", "t"),
        ('{"path": 5}', "t(5)"),
    ],
)
def test_summary(arguments: str, expected: str) -> None:
    assert summarize(ToolCall(id="c", name="t", arguments_json=arguments)) == expected


class TestMarkdown:
    @pytest.mark.parametrize(
        "blocks",
        [
            ["one\nmore\n\n", "two\n\n", "three"],
            ["```\na\n\nb\n```\n\n", "after"],
            ["- a\n\n  inside\n\n", "- b"],
            ["\n\nlate start\n\n", "x"],
            ["~~~\n```\n\nx"],
        ],
    )
    def test_blocks_do_not_depend_on_how_text_arrives(self, blocks: list[str]) -> None:
        text = "".join(blocks)
        for size in (1, 3, len(text)):
            stream = MarkdownStream()
            found = [b for i in range(0, len(text), size) for b in stream.add(text[i : i + size])]
            assert [*found, stream.finish()] == blocks

    def test_hidden_characters_and_links_are_shown(self) -> None:
        output = io.StringIO()
        text = "a \x1b[2J &#x202e; &#x1b;]0;x [click](http://bad.example) `&amp;`"
        Console(file=output, force_terminal=True, width=200).print(SafeMarkdown(text))
        shown = output.getvalue()
        assert "\x1b[2J" not in shown
        assert "\x1b]" not in shown
        assert "\u202e" not in shown
        assert "http://bad.example" in shown


class TestDescription:
    def describe(self, path: Path, content: str) -> tuple[str, list[str]]:
        arguments = json.dumps({"path": "a.txt", "content": content})
        call = ToolCall(id="c", name="write_file", arguments_json=arguments)
        title, lines = _describe(call, path)
        return title, [text for text, _ in lines]

    def test_new_file(self, tmp_path: Path) -> None:
        assert self.describe(tmp_path, "x\ny") == ("Write a.txt", ["x", "y"])

    def test_change(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("one\ntwo\n")
        title, lines = self.describe(tmp_path, "one\n2\n")
        assert title == "Change a.txt"
        assert lines == ["@@ -1,3 +1,3 @@", " one", "-two", "+2", " "]

    def test_every_difference_shows(self, tmp_path: Path) -> None:
        for new in ("one", "one\r\n", "one \n", "one\n\n"):
            (tmp_path / "a.txt").write_text("one\n")
            assert len(self.describe(tmp_path, new)[1]) > 1
        assert self.describe(tmp_path, "one\n")[1] == ["(no changes)"]

    def test_unexpected_arguments_are_shown(self) -> None:
        call = ToolCall(
            id="c", name="run_command", arguments_json='{"command": "ls", "extra": "x"}'
        )
        assert "extra: x" in [text for text, _ in _describe(call, None)[1]]


def edit(workspace: Path, **arguments: object) -> str:
    values = {"path": "a", "old_text": "two", "new_text": "2"} | arguments
    call = ToolCall(id="c", name="edit_file", arguments_json=json.dumps(values))
    title, lines = _describe(call, workspace)
    return "\n".join([title, *(text for text, _ in lines)])


def test_edits_are_shown_as_diffs(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("one\ntwo\ntwo\nthree\n")
    assert "Change a" in edit(tmp_path)
    assert "won't work: the old text appears 2 times" in edit(tmp_path)
    assert "-two\n-two\n+2\n+2" in edit(tmp_path, replace_all=True)
    # Anything unusual is shown as it is, as what it would do isn't certain.
    for odd in ({"replace_all": "false"}, {"extra": 1}, {"path": "missing"}):
        shown = edit(tmp_path, **odd)
        assert "old_text: two" in shown
        assert "new_text: 2" in shown


def test_logo() -> None:
    def draw(
        width: int, height: int, colors: Literal["truecolor"] | None = "truecolor"
    ) -> Text | None:
        return logo(Console(color_system=colors, width=width, height=height, force_terminal=True))

    def size(picture: Text | None) -> tuple[int, int]:
        assert picture is not None
        lines = picture.split("\n")
        assert len({line.cell_len for line in lines}) == 1
        return lines[0].cell_len, len(lines)

    if draw(100, 50) is None:
        pytest.skip("there is no logo in this copy")
    # It grows with the window, in both directions.
    assert size(draw(122, 50)) > size(draw(100, 50))
    assert size(draw(122, 50)) > size(draw(122, 16))
    assert draw(60, 50) is None
    assert draw(100, 50, None) is None


class TestPlatform:
    @pytest.mark.parametrize(
        ("platform", "expected"),
        [("linux", None), ("win32", "WSL2"), ("darwin", "macOS"), ("freebsd14", "freebsd14")],
    )
    def test_only_linux(self, platform: str, expected: str | None) -> None:
        problem = unsupported(platform)
        assert problem is None if expected is None else expected in (problem or "")

    def test_stops_before_anything_else(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        with pytest.raises(SystemExit) as stopped:
            start.main()
        assert stopped.value.code == 1

    def test_start_imports_nothing_of_derricks(self) -> None:
        source = Path(start.__file__).read_text()
        assert set(imported_names(source, "derrick_cli")) == {"sys", "derrick_cli.main"}


class TestPlanView:
    """Plans were written by a model, so everything shown from one is made safe first."""

    @staticmethod
    def shown(content: RenderableType) -> str:
        console = Console(record=True, width=200, highlight=False)
        console.print(content)
        return console.export_text()

    def plan(self, tmp_path: Path, **fields: Any) -> Plan:
        (tmp_path / "app.py").write_text("")
        return make_plan(tmp_path, **fields)

    def test_everything_is_shown(self, tmp_path: Path) -> None:
        data = draft(
            summary="Write the rows out.",
            requirements=[{"id": "r1", "text": "export CSV", "source": "inferred"}],
            steps=[step(depends_on=[], verification=["pytest"], detail="Use csv.writer")],
            questions=[
                {"text": "Which columns?", "blocking": True},
                {"text": "Any header?", "blocking": False},
            ],
        )
        plan = self.plan(tmp_path, data=data, warnings=("Git couldn't be used.",))
        text = self.shown(show_plan(plan, NOW))
        for expected in (
            "Export CSV",
            f"Plan      {plan.id}, version 1",
            "Status    draft",
            "Risk      medium  worked out by Derrick",
            "Model     p/m",
            "Expires   ",
            "Git       not used",
            "Write the rows out.",
            "r1  export CSV  (inferred: check you want this)",
            "c1  a CSV is written  (covers r1)",
            "1. do s1 [s1] medium",
            "   Use csv.writer",
            "   Change    app.py",
            "   Meets     c1",
            "   Check     pytest",
            "   Risk      ",
            "• must be answered: Which columns?",
            "• Any header?",
            "! Git couldn't be used.",
        ):
            assert expected in text, expected

    def test_hostile_text_is_made_safe(self, tmp_path: Path) -> None:
        secret = "sk-or-v1-" + "ab" * 32
        data = draft(goal="Export\x1b[2J‮", steps=[step(detail=f"key {secret}")])
        plan = self.plan(tmp_path, data=data)
        # As if kept before secrets were removed: they are removed again when shown.
        plan = plan.model_copy(
            update={"draft": plan.draft.model_copy(update={"summary": f"uses {secret}"})}
        )
        for content in (show_plan(plan, NOW), plans_table([plan]), summary(plan)):
            text = self.shown(content)
            assert "\x1b" not in text
            assert "‮" not in text
            assert secret not in text
        assert "\\u001b[2J\\u202e" in self.shown(show_plan(plan, NOW))

    def test_git_baseline(self, tmp_path: Path) -> None:
        git = GitBaseline(head="0123456789abcdef", branch="main", dirty=frozenset({"app.py"}))
        plan = self.plan(tmp_path).model_copy(update={"git": git})
        assert "main at 0123456789ab, 1 uncommitted file" in self.shown(show_plan(plan, NOW))

    def test_a_decided_plan_has_no_expiry(self, tmp_path: Path) -> None:
        plan = self.plan(tmp_path).with_status(PlanStatus.APPROVED, NOW)
        text = self.shown(show_plan(plan, NOW))
        assert "Expires" not in text
        assert "Decided" in text
        assert "approved" in self.shown(plans_table([plan]))

    def test_summary_says_what_blocks_approval(self, tmp_path: Path) -> None:
        data = draft(questions=[{"text": "Which columns?", "blocking": True}])
        text = self.shown(summary(self.plan(tmp_path, data=data)))
        assert "questions that must be answered first" in text

    def test_the_planning_tools_have_names(self) -> None:
        assert summarize(ToolCall(id="c", name="inspect_repository", arguments_json="{}")) == (
            "Look at the project"
        )
        assert summarize(ToolCall(id="c", name="submit_plan", arguments_json="{}")) == (
            "Propose a plan"
        )


class TestMakePlan:
    @pytest.mark.anyio
    async def test_only_its_own_task_is_followed(self, tmp_path: Path) -> None:
        """Another task's events, even its end, never stop or change this one."""
        sent: list[Any] = []
        ours: list[AgentEvent] = []

        @contextmanager
        def subscribe() -> Iterator[AsyncIterator[AgentEvent]]:
            async def events() -> AsyncIterator[AgentEvent]:
                request_id = sent[0].request_id
                for event in ours or [
                    TaskStarted(task_id="other", sequence=0, request_id="elsewhere"),
                    TaskStarted(task_id="mine", sequence=0, request_id=request_id),
                    TaskCompleted(task_id="other", sequence=1, text="not mine"),
                    ToolCallRequested(
                        task_id="mine",
                        sequence=1,
                        call=ToolCall(id="c", name="submit_plan", arguments_json="{}"),
                    ),
                    TaskCompleted(task_id="mine", sequence=2, text="mine"),
                ]:
                    yield event

            yield events()

        latest = AsyncMock(return_value=None)
        engine = SimpleNamespace(
            runtime=SimpleNamespace(subscribe=subscribe, send=sent.append),
            plans=SimpleNamespace(latest_for_task=latest),
        )
        console = Console(record=True, width=200)
        await planning.make_plan(
            cast(Any, engine),
            Terminal(console),
            goal="Export CSV",
            model=ModelRef(provider="p", model="m"),
            workspace=tmp_path,
        )
        text = console.export_text()
        assert "Propose a plan" in text
        assert "not mine" not in text
        assert "mine" in text
        latest.assert_awaited_once_with("mine")
        (start,) = sent
        assert start.purpose is TaskPurpose.PLAN

    @pytest.mark.anyio
    async def test_the_closing_summary_is_rendered_markdown(self, tmp_path: Path) -> None:
        sent: list[Any] = []

        @contextmanager
        def subscribe() -> Iterator[AsyncIterator[AgentEvent]]:
            async def events() -> AsyncIterator[AgentEvent]:
                yield TaskStarted(task_id="t", sequence=0, request_id=sent[0].request_id)
                text = "Adds **/health**, which returns `HTTP 200`. \x1b[31m\u202e"
                yield TaskCompleted(task_id="t", sequence=1, text=text)

            yield events()

        engine = SimpleNamespace(
            runtime=SimpleNamespace(subscribe=subscribe, send=sent.append),
            plans=SimpleNamespace(latest_for_task=AsyncMock(return_value=None)),
        )
        console = Console(record=True, width=200)
        await planning.make_plan(
            cast(Any, engine),
            Terminal(console),
            goal="Add a health check",
            model=ModelRef(provider="p", model="m"),
            workspace=tmp_path,
        )
        text = console.export_text()
        assert "Adds /health, which returns HTTP 200." in text
        assert "**" not in text
        assert "\x1b" not in text
        assert "\u202e" not in text


class TestOldKeyFileNotice:
    @pytest.fixture(autouse=True)
    def keys_in_old_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(auth, "keys_in_old_file", lambda config: True)

    @staticmethod
    def said(**options: bool) -> bool:
        console = Console(record=True, width=200)
        auth.warn_about_old_file(Terminal(console), Config(), **options)
        return auth.OLD_FILE_NOTICE in console.export_text()

    def test_once_a_day(self) -> None:
        assert self.said()
        assert not self.said()
        marker = data_dir() / "old-key-file-notice"
        day_ago = time.time() - 24 * 60 * 60 - 1
        os.utime(marker, (day_ago, day_ago))
        assert self.said()
        assert not self.said()

    def test_always_when_asked(self) -> None:
        assert self.said()
        assert self.said(always=True)

    def test_said_if_when_it_was_last_said_cant_be_noted(self) -> None:
        data_dir().parent.mkdir(parents=True)
        data_dir().write_text("not a directory")
        assert self.said()
        assert self.said()

    def test_never_without_keys_in_the_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(auth, "keys_in_old_file", lambda config: False)
        assert not self.said(always=True)


class TestDecidingAgain:
    @pytest.mark.parametrize(
        ("status", "decision", "said"),
        [
            (PlanStatus.APPROVED, PlanStatus.APPROVED, "is already approved."),
            (PlanStatus.IN_PROGRESS, PlanStatus.APPROVED, "is already approved, and is being"),
            (PlanStatus.COMPLETED, PlanStatus.APPROVED, "was already approved, and has been"),
            (PlanStatus.REJECTED, PlanStatus.REJECTED, "is already rejected."),
        ],
    )
    def test_says_so_and_changes_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: PlanStatus,
        decision: PlanStatus,
        said: str,
    ) -> None:
        console = Console(record=True, width=200)
        monkeypatch.setattr(main, "terminal", Terminal(console))
        plan = make_plan(tmp_path).model_copy(update={"status": status})
        assert main._already(plan, decision)
        assert said in console.export_text()

    @pytest.mark.parametrize(
        ("status", "decision"),
        [
            (PlanStatus.DRAFT, PlanStatus.APPROVED),
            (PlanStatus.APPROVED, PlanStatus.REJECTED),
            (PlanStatus.REJECTED, PlanStatus.APPROVED),
            (PlanStatus.CANCELLED, PlanStatus.APPROVED),
        ],
    )
    def test_anything_else_is_left_to_the_store(
        self, tmp_path: Path, status: PlanStatus, decision: PlanStatus
    ) -> None:
        plan = make_plan(tmp_path).model_copy(update={"status": status})
        assert not main._already(plan, decision)
