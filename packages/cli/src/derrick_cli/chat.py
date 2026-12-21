"""Chatting with Derrick."""

import asyncio
import signal
from contextlib import suppress
from pathlib import Path

from derrick_engine.config import ConfigError, set_default_model
from derrick_engine.contracts import (
    AgentEvent,
    CancelTask,
    ContextShortened,
    ExecutionResult,
    ExecutionStatus,
    ModelCallCompleted,
    ModelCallFailed,
    ModelCallWaiting,
    ModelRef,
    PermissionRequested,
    ProviderError,
    ResolvePermission,
    StartTask,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskStarted,
    TextDelta,
    ToolCallRequested,
    ToolExecutionFinished,
    ToolExecutionStarted,
    new_id,
)
from derrick_engine.host import Engine, UndoError
from derrick_engine.instructions import (
    WORKSPACE_FILE,
    InstructionError,
    read_workspace_instructions,
)
from derrick_engine.memory import MemoryProblem
from derrick_engine.runtime import CommandError
from derrick_engine.sessions import SessionError
from rich.table import Table
from rich.text import Text

from derrick_cli.auth import with_hint
from derrick_cli.input import InputBox, choose, search
from derrick_cli.markdown import MarkdownStream
from derrick_cli.models import UsageError, parse_model
from derrick_cli.permission import ask_permission, summarize
from derrick_cli.terminal import Terminal, no_echo
from derrick_cli.text import clean, trying_again, waiting, warn_if_secret
from derrick_cli.undo import undo

COMMANDS = {
    "/help": "show what you can do",
    "/model": "change the model",
    "/new": "start a new conversation",
    "/resume": "go back to an earlier conversation",
    "/undo": "undo Derrick's last change to your files",
    "/remember": "remember something about this project",
    "/memory": "see what Derrick remembers, and remove things",
    "/exit": "leave",
}

_HELP = [
    *COMMANDS.items(),
    ("", ""),
    ("Ctrl+C", "stop what Derrick is doing"),
    ("Ctrl+D", "leave"),
    ("Alt+Enter", "start a new line"),
]
_OUTPUT_LINES = 8
# Otherwise the model would think that its change was still there.
_UNDONE = (
    "[I used /undo, which put some files back as they were before your changes. "
    "Read files again before relying on what is in them.]"
)


class Chat:
    def __init__(
        self,
        engine: Engine,
        terminal: Terminal,
        *,
        model: ModelRef,
        workspace: Path | None,
        session_id: str | None = None,
    ) -> None:
        self._engine = engine
        self._terminal = terminal
        self._model = model
        self._workspace = workspace
        self._session_id = session_id or new_id()
        self._task_id: str | None = None
        self._declined: set[str] = set()
        self._undone = False
        self._tokens = 0
        self._answer_text = MarkdownStream()
        self._input = InputBox(COMMANDS, self._status)

    async def run(self) -> None:
        """Chat until the user leaves."""
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGINT, self._cancel)
        try:
            while True:
                self._terminal.say()
                try:
                    text = await self._input.ask()
                except EOFError:
                    return
                except KeyboardInterrupt:
                    self._terminal.say("To leave, type /exit or press Ctrl+D.", "dim")
                    continue
                if text:
                    self._terminal.say(f"> {text}", "bold")
                if text.startswith("/"):
                    if not await self._command(text):
                        return
                elif text:
                    await self._prompt(text)
        finally:
            loop.remove_signal_handler(signal.SIGINT)

    def _status(self) -> str:
        parts = [_name(self._model)]
        if self._workspace:
            parts.append(self._workspace.name)
        if self._tokens:
            parts.append(f"{self._tokens:,} tokens")
        return " · ".join([*parts, "/ for commands"])

    async def _command(self, text: str) -> bool:
        """Carry out a command, returning whether to continue."""
        name, _, argument = text.partition(" ")
        possible = [command for command in COMMANDS if command.startswith(name)]
        if name in COMMANDS:
            possible = [name]
        if len(possible) != 1:
            self._terminal.say(f"There is no {name} command. Try /help.", "yellow")
            return True
        match possible[0]:
            case "/exit":
                return False
            case "/help":
                table = Table.grid(padding=(0, 3))
                for key, meaning in _HELP:
                    table.add_row(f"  {key}", Text(meaning, "dim"))
                self._terminal.show(table)
            case "/new":
                self._session_id = new_id()
                self._tokens = 0
                self._terminal.say("Started a new conversation.", "dim")
            case "/model":
                await self._change_model(argument.strip())
            case "/resume":
                await self._resume()
            case "/undo":
                await self._undo()
            case "/remember":
                await self._remember(argument.strip())
            case "/memory":
                await self._show_memories()
        return True

    async def _change_model(self, name: str) -> None:
        try:
            if not name:
                name = await search("Model:", await self._find_models())
            model = parse_model(name, self._engine.config)
            set_default_model(model)
        except (KeyboardInterrupt, EOFError):
            return
        except (UsageError, ConfigError) as exc:
            self._terminal.error(str(exc))
            return
        self._model = model
        self._terminal.say(f"Using {_name(model)} from now on.", "dim")

    async def _find_models(self) -> list[str]:
        """Every model that can be used, leaving out providers that don't work."""
        self._terminal.start_activity("Finding models")
        providers = list(self._engine.config.providers)
        try:
            found = await asyncio.gather(
                *map(self._engine.list_models, providers), return_exceptions=True
            )
        finally:
            self._terminal.stop_activity()
        names: list[str] = []
        for provider, models in zip(providers, found, strict=True):
            if isinstance(models, ProviderError):
                continue
            if isinstance(models, BaseException):
                raise models
            # Anything with odd characters is not a name worth suggesting.
            names += [f"{provider}/{model}" for model in sorted(models) if clean(model) == model]
        if not names:
            raise UsageError("no provider works. To find out why: derrick doctor")
        return names

    async def _resume(self) -> None:
        try:
            sessions = [
                session
                for session in await self._engine.sessions.list(100)
                if session.workspace == self._workspace and session.id != self._session_id
            ][:9]
            if not sessions:
                self._terminal.say("There are no others about this project.", "dim")
                return
            chosen = await choose(
                "Which conversation?", [(session.id, session.title) for session in sessions]
            )
        except (KeyboardInterrupt, EOFError):
            return
        except SessionError as exc:
            self._terminal.error(str(exc))
            return
        self._session_id = chosen
        self._tokens = 0
        title = next(session.title for session in sessions if session.id == chosen)
        self._terminal.say(f"Continuing: {title}", "dim")

    async def _undo(self) -> None:
        if self._workspace is None:
            self._terminal.say("There is nothing to undo, because there is no project.", "dim")
            return
        try:
            if await undo(self._engine, self._terminal, self._workspace, self._session_id):
                self._undone = True
        except (KeyboardInterrupt, EOFError):
            self._terminal.say("Nothing was changed.", "dim")
        except UndoError as exc:
            self._terminal.error(f"can't undo: {exc}")

    async def _remember(self, text: str) -> None:
        if self._workspace is None:
            self._terminal.say("There is no project to remember things about.", "yellow")
            return
        if not text:
            self._terminal.say("Say what: /remember we use tabs, not spaces", "yellow")
            return
        try:
            await self._engine.memory.add(self._workspace, text)
        except MemoryProblem as exc:
            self._terminal.error(str(exc))
            return
        self._terminal.say("Derrick will remember that about this project.", "dim")

    async def _show_memories(self) -> None:
        try:
            memories = await self._engine.memory.list(self._workspace) if self._workspace else ()
            if not memories:
                self._terminal.say("Nothing yet. To add something: /remember", "dim")
                return
            chosen = await choose(
                "What Derrick remembers about this project. Choose one to remove:",
                [("", "Keep them all"), *((memory.id, memory.text) for memory in memories)],
            )
            if chosen:
                await self._engine.memory.remove(chosen)
                self._terminal.say("Forgotten.", "dim")
        except (KeyboardInterrupt, EOFError):
            return
        except MemoryProblem as exc:
            self._terminal.error(str(exc))

    async def _prompt(self, text: str) -> None:
        try:
            await self._check_instructions()
        except (KeyboardInterrupt, EOFError):
            self._terminal.say("Stopped.", "yellow")
            return
        warn_if_secret(self._terminal, text)
        with no_echo(), self._engine.runtime.subscribe() as events:
            try:
                self._engine.runtime.send(
                    StartTask(
                        request_id=new_id(),
                        session_id=self._session_id,
                        prompt=f"{_UNDONE}\n\n{text}" if self._undone else text,
                        model=self._model,
                        workspace=self._workspace,
                    )
                )
            except CommandError as exc:
                self._terminal.error(str(exc))
                return
            self._undone = False
            self._terminal.start_activity("Thinking")
            try:
                async for event in events:
                    await self._show(event)
                    if isinstance(event, (TaskCompleted, TaskFailed, TaskCancelled)):
                        break
            finally:
                self._task_id = None
                self._answer_text.finish()
                self._terminal.end_answer()
                self._terminal.stop_activity()

    def _cancel(self) -> None:
        """Stop the current task, when the user presses Ctrl+C."""
        if self._task_id is not None:
            with suppress(CommandError):  # it has just finished
                self._engine.runtime.send(CancelTask(task_id=self._task_id))

    async def _check_instructions(self) -> None:
        """Ask before following a workspace's instructions, if they are new or changed."""
        if self._workspace is None:
            return
        try:
            text = read_workspace_instructions(self._workspace)
        except InstructionError as exc:
            if str(exc) not in self._declined:
                self._declined.add(str(exc))
                self._terminal.say(f"Ignoring {WORKSPACE_FILE}: {exc}", "yellow")
            return
        approvals = self._engine.approvals
        if not text or text in self._declined or approvals.is_approved(self._workspace, text):
            return
        self._terminal.say(
            f"This project has a {WORKSPACE_FILE} with instructions for Derrick:", "bold yellow"
        )
        self._terminal.say(text, indent=4)
        question = "Follow them? Only say yes if you trust them."
        if await choose(question, [("y", "Yes"), ("n", "No")]) == "y":
            await approvals.approve(self._workspace, text)
        else:
            self._declined.add(text)

    async def _show(self, event: AgentEvent) -> None:
        terminal = self._terminal
        match event:
            case TaskStarted():
                self._task_id = event.task_id
            case TextDelta():
                for block in self._answer_text.add(event.text):
                    terminal.show_block(block)
                terminal.show_partial(self._answer_text.partial)
            case ModelCallCompleted():
                terminal.show_block(self._answer_text.finish())
                terminal.end_answer()
                if event.usage:
                    self._tokens = event.usage.input_tokens + event.usage.output_tokens
            case ToolCallRequested():
                terminal.say(f"\n● {summarize(event.call)}", "bold")
            case PermissionRequested():
                await self._answer(event)
            case ToolExecutionStarted():
                terminal.start_activity("Working")
            case ToolExecutionFinished():
                self._show_result(event.result)
                terminal.start_activity("Thinking")
            case ModelCallFailed():
                self._answer_text.finish()
                terminal.end_answer()
                if event.will_retry:
                    terminal.say(trying_again(event), "yellow")
            case ModelCallWaiting():
                terminal.say(waiting(event), "yellow")
            case ContextShortened():
                terminal.say("\nThis chat is getting long, so Derrick summarized the start.", "dim")
            case TaskFailed():
                self._keep_unfinished()
                terminal.error(with_hint(event.message, event.provider_error))
            case TaskCancelled():
                self._keep_unfinished()
                terminal.say("\nStopped.", "yellow")
            case _:
                pass

    def _keep_unfinished(self) -> None:
        """Leave what the model had written so far on the screen."""
        self._terminal.show_block(self._answer_text.finish())

    async def _answer(self, event: PermissionRequested) -> None:
        self._terminal.stop_activity()
        try:
            decision = await ask_permission(
                self._terminal, event.call, self._workspace, event.permissions
            )
        except (KeyboardInterrupt, EOFError):
            self._cancel()
            return
        with suppress(CommandError):  # the task has just ended
            self._engine.runtime.send(
                ResolvePermission(
                    task_id=event.task_id,
                    permission_request_id=event.permission_request_id,
                    decision=decision,
                )
            )

    def _show_result(self, result: ExecutionResult) -> None:
        output = result.output.rstrip()
        lines = [(line, "dim") for line in output.split("\n") if line]
        if not result.error and result.tool_name in (
            "read_file",
            "list_files",
            "find_files",
            "search_files",
        ):
            # The output is for the model. The user has the files already.
            count = len(output.split("\n"))
            unit = "line" if result.tool_name == "read_file" else "item"
            lines = [(f"{count} {unit}{'' if count == 1 else 's'}", "dim")]
        elif (hidden := len(lines) - _OUTPUT_LINES) > 1:
            lines = [*lines[:_OUTPUT_LINES], (f"… {hidden} more lines", "dim italic")]
        if result.error:
            style = "yellow" if result.status is ExecutionStatus.DENIED else "red"
            lines.insert(0, (result.error, style))
        grid = Table.grid()
        grid.add_column(width=5)
        grid.add_column()
        for index, (line, style) in enumerate(lines or [("(no output)", "dim")]):
            grid.add_row("" if index else "  └", Text(clean(line), style))
        self._terminal.show(grid)


def _name(model: ModelRef) -> str:
    return f"{model.provider}/{model.model}"
