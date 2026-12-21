"""Showing things to the user, and asking simple questions."""

import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from getpass import getpass
from time import monotonic

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.padding import Padding
from rich.spinner import Spinner
from rich.styled import Styled
from rich.table import Table
from rich.text import Text

from derrick_cli.markdown import SafeMarkdown
from derrick_cli.text import clean

with suppress(ImportError):  # not on Windows
    import readline  # noqa: F401 - makes input() editable

ORANGE = "#ff7a1a"


class Terminal:
    """Text given to it is cleaned before it is shown."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console(highlight=False)
        self._live: Live | None = None
        self._activity = ""
        self._since = 0.0
        self._partial = ""
        self._bulleted = False
        self._spinner = Spinner("dots", style=ORANGE)

    @property
    def interactive(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def show(self, content: RenderableType) -> None:
        """Show something that is already safe."""
        self.console.print(content)

    def say(self, text: str = "", style: str = "", *, indent: int = 0) -> None:
        content = Text(clean(text), style)
        self.show(Padding(content, (0, 0, 0, indent), expand=False) if indent else content)

    def say_markdown(self, text: str, style: str = "") -> None:
        """Show Markdown from a model, cleaned."""
        if text.strip():
            self.show(Styled(SafeMarkdown(text.strip("\n")), style))

    def error(self, text: str) -> None:
        self.say(f"Error: {text}", "red")

    # What is happening now, at the bottom of the screen.

    def start_activity(self, text: str) -> None:
        """Show that something is happening, with a timer."""
        self._activity = text
        if self._live is None:
            self._since = monotonic()
            self._live = Live(
                get_renderable=self._render_activity,
                console=self.console,
                transient=True,
                refresh_per_second=10,
            )
            self._live.start()

    def stop_activity(self) -> None:
        if self._live is not None:
            live, self._live = self._live, None
            live.stop()

    def _render_activity(self) -> RenderableType:
        seconds = int(monotonic() - self._since)
        status = Table.grid(padding=(0, 1))
        status.add_row(
            self._spinner,
            Text.assemble((f"{self._activity}… ", ORANGE), (f"{seconds}s · Ctrl+C to stop", "dim")),
        )
        if not self._partial.strip():
            return Group("", status)
        # Only the end, because what doesn't fit on the screen can't be erased.
        lines = self._partial.split("\n")[-max(3, self.console.height // 3) :]
        return Group("", self._answer("\n".join(lines)), "", status)

    # A model's answer.

    def show_partial(self, text: str) -> None:
        """Show an unfinished block, until it is finished."""
        self._partial = text

    def show_block(self, text: str) -> None:
        """Show a finished block."""
        self._partial = ""
        if text.strip():
            self.show(Group("", self._answer(text)))
            self._bulleted = True

    def end_answer(self) -> None:
        self._partial = ""
        self._bulleted = False

    def _answer(self, text: str) -> RenderableType:
        grid = Table.grid()
        grid.add_column(width=2)
        grid.add_column()
        grid.add_row(Text("" if self._bulleted else "●", ORANGE), SafeMarkdown(text.strip("\n")))
        return grid

    # Simple questions. These block the event loop, so are not for use during a chat.

    def ask(self, question: str) -> str:
        """Read a line. Raises `KeyboardInterrupt` for Ctrl+C and `EOFError` for Ctrl+D."""
        with _interruptible():
            return input(question)

    def ask_secret(self, question: str) -> str:
        with _interruptible():
            return getpass(question)


@contextmanager
def _interruptible() -> Iterator[None]:
    """asyncio replaces the handler that interrupts input()."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


@contextmanager
def no_echo() -> Iterator[None]:
    """Don't show what is typed, as it would spoil the display."""
    try:
        import termios
    except ImportError:  # on Windows
        yield
        return
    settings = termios.tcgetattr(sys.stdin)
    quiet = settings.copy()
    quiet[3] &= ~termios.ECHO
    termios.tcsetattr(sys.stdin, termios.TCSANOW, quiet)
    try:
        yield
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSANOW, settings)
