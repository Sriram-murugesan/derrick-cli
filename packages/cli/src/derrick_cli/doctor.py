"""Finding what's wrong with the user's setup."""

import shutil
import sys

from derrick_engine.config import ConfigError, load_config
from derrick_engine.contracts import ModelRef, ProviderError, TaskOrigin
from derrick_engine.host import Engine, open_engine
from derrick_engine.storage import StorageError

from derrick_cli.auth import OLD_FILE_NOTICE, keys_in_old_file
from derrick_cli.terminal import Terminal


class Doctor:
    def __init__(self, terminal: Terminal) -> None:
        self._terminal = terminal
        self.healthy = True

    async def examine(self) -> None:
        try:
            config = load_config()
            self._good("Your settings are valid")
            if keys_in_old_file(config):
                self._warn(OLD_FILE_NOTICE)
            async with open_engine(config, TaskOrigin.CLI) as engine:
                self._good("The database works")
                self._check_sandbox(engine)
                await self._check_model(engine)
        except (ConfigError, StorageError) as exc:
            self._bad(str(exc))

    def _check_sandbox(self, engine: Engine) -> None:
        sandbox = engine.sandbox
        if sandbox is not None:
            self._good("The sandbox works, so Derrick can run commands")
            if not sandbox.limits.whole_command:
                self._warn("Memory limits are weaker, because systemd can't be used")
        elif sys.platform != "linux":
            self._warn("Derrick can't run commands, because the sandbox needs Linux")
        elif shutil.which("bwrap") is None:
            self._bad(
                "Derrick can't run commands, because bubblewrap isn't installed",
                "On Ubuntu or Debian: sudo apt install bubblewrap",
            )
        else:
            self._bad(
                "Derrick can't run commands, because your system blocks bubblewrap",
                "Ubuntu 24.04 and later may need an AppArmor profile that allows bwrap to "
                "use user namespaces",
            )

    async def _check_model(self, engine: Engine) -> None:
        model = engine.config.default_model
        if model is None:
            self._bad("No model has been chosen", "Run: derrick setup")
            return
        name = f"{model.provider}/{model.model}"
        try:
            if model.model not in await engine.list_models(model.provider):
                self._bad(f"{model.provider} doesn't have {model.model}", _find_model(model))
                return
            capabilities = await engine.capabilities(model)
        except ProviderError as exc:
            self._bad(f"Can't use {name}: {exc}", "Check your connection, or run: derrick setup")
            return
        self._good(f"{name} is available")
        if capabilities.tool_calling:
            self._good("It supports tools")
        else:
            self._bad(
                "It isn't known to support tools, which Derrick needs",
                "Choose another: derrick models use PROVIDER/MODEL",
            )

    def _good(self, text: str) -> None:
        self._terminal.say(f"✓ {text}", "green")

    def _warn(self, text: str) -> None:
        self._terminal.say(f"! {text}", "yellow")

    def _bad(self, text: str, fix: str = "") -> None:
        self.healthy = False
        self._terminal.say(f"✗ {text}", "red")
        if fix:
            self._terminal.say(fix, indent=2)


def _find_model(model: ModelRef) -> str:
    return f"See what it has: derrick models list {model.provider}"
