"""API keys, and whether providers work. Keys are never shown."""

import time

from derrick_engine.config import (
    Config,
    KeySource,
    delete_api_key,
    find_api_keys,
    key_names,
    keychain_problem,
    move_old_keys,
    old_key_file,
    set_api_key,
)
from derrick_engine.contracts import ProviderError, ProviderErrorKind
from derrick_engine.host import try_provider
from derrick_engine.storage import data_dir
from pydantic import SecretStr

from derrick_cli.models import UsageError
from derrick_cli.terminal import Terminal

OLD_FILE_NOTICE = (
    "Your API keys are in a plain-text file. To move them to your keychain: derrick auth migrate"
)
# Every command used to say so, which made it easy to stop reading.
_NOTICE_EVERY_SECONDS = 24 * 60 * 60

_HINTS = {
    ProviderErrorKind.AUTHENTICATION: "To check your API keys: derrick auth status",
    ProviderErrorKind.RATE_LIMITED: "Too many requests. Wait a little, then try again.",
    ProviderErrorKind.QUOTA_EXHAUSTED: (
        "Your account's credits or allowance are used up. Check your account, or choose another "
        "model: derrick models use PROVIDER/MODEL"
    ),
    ProviderErrorKind.MODEL_NOT_FOUND: "To see the models you can use: derrick models list",
    ProviderErrorKind.CONTEXT_TOO_LONG: "Start a new conversation, or ask about less at once.",
    ProviderErrorKind.TIMEOUT: "It didn't answer in time. Try again later.",
    ProviderErrorKind.UNAVAILABLE: "Check your internet connection, or try again later.",
}


def explain(error: ProviderError) -> str:
    """A provider's error, and what the user can do about it."""
    return with_hint(str(error), error.kind)


def with_hint(message: str, kind: ProviderErrorKind | None) -> str:
    hint = _HINTS.get(kind) if kind else None
    return f"{message}. {hint}" if hint else message


def describe_key(
    config: Config, provider: str, found: dict[str, tuple[SecretStr, KeySource]]
) -> str:
    name = key_names(config).get(provider)
    if name is None:
        return "needs no API key"
    if name not in found:
        return f"no API key (run: derrick auth login {provider}, or set {name})"
    match found[name][1]:
        case KeySource.ENVIRONMENT:
            return f"API key from the environment variable {name}"
        case KeySource.KEYCHAIN:
            return "API key in your keychain"
        case KeySource.OLD_FILE:
            return "API key in a plain-text file (run: derrick auth migrate)"


def show_status(terminal: Terminal, config: Config) -> None:
    found = find_api_keys(config)
    width = max(map(len, config.providers))
    for provider in config.providers:
        text = describe_key(config, provider, found)
        style = "yellow" if text.startswith(("no ", "API key in a plain")) else ""
        terminal.say(f"{provider:<{width}}  {text}", style)
    problem = keychain_problem()
    terminal.say()
    if problem:
        terminal.say(
            f"Keys can't be saved, because {problem}. Use environment variables instead.", "yellow"
        )
    else:
        terminal.say("Keys you save are kept in your system's keychain.", "dim")


def keys_in_old_file(config: Config) -> bool:
    """Whether any key in use is still in the plain-text file keys used to be kept in."""
    if not old_key_file().exists():
        return False
    return any(source is KeySource.OLD_FILE for _, source in find_api_keys(config).values())


def warn_about_old_file(terminal: Terminal, config: Config, *, always: bool = False) -> None:
    """Say if keys are still in the plain-text file: once a day, unless `always`."""
    if keys_in_old_file(config) and (always or _notice_due()):
        terminal.say(OLD_FILE_NOTICE, "yellow")


def _notice_due() -> bool:
    """Whether a day has passed since the notice was last shown, noting that it now is.

    If that can't be told or noted, it is shown: too often is better than never.
    """
    marker = data_dir() / "old-key-file-notice"
    try:
        if time.time() - marker.stat().st_mtime < _NOTICE_EVERY_SECONDS:
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return True
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker.touch(mode=0o600)
    except OSError:
        pass
    return True


def _key_name(config: Config, provider: str) -> str:
    if provider not in config.providers:
        raise UsageError(
            f"there is no provider called {provider!r}. Yours are: {', '.join(config.providers)}"
        )
    name = key_names(config).get(provider)
    if name is None:
        raise UsageError(f"{provider} doesn't need an API key")
    return name


async def log_in(terminal: Terminal, config: Config, provider: str) -> None:
    """Ask for a key, and keep it only if the provider accepts it."""
    name = _key_name(config, provider)
    if problem := keychain_problem():
        raise UsageError(f"keys can't be saved, because {problem}. Set {name} instead")
    while True:
        key = terminal.ask_secret(f"Paste your {provider} API key (it won't be shown): ").strip()
        if not key:
            raise UsageError("no key was given, so nothing changed")
        if await check_key(terminal, config, provider, SecretStr(key)):
            break
    set_api_key(name, key)
    terminal.say("Saved in your keychain.", "green")
    found = find_api_keys(config)
    if found.get(name, (None, None))[1] is KeySource.ENVIRONMENT:
        terminal.say(
            f"{name} is also set in your environment, and Derrick uses that one first.", "yellow"
        )


async def check_key(terminal: Terminal, config: Config, provider: str, key: SecretStr) -> bool:
    """Whether to keep a key. False if the provider refused it."""
    terminal.start_activity("Checking the key")
    try:
        await try_provider(config, provider, key=key)
    except ProviderError as exc:
        if exc.kind is ProviderErrorKind.AUTHENTICATION:
            terminal.say(f"{provider} refused that key. Try again, or press Ctrl+C.", "yellow")
            return False
        terminal.say(f"The key couldn't be checked now: {explain(exc)}", "yellow")
        return True
    finally:
        terminal.stop_activity()
    terminal.say(f"{provider} accepted the key.", "green")
    return True


def log_out(terminal: Terminal, config: Config, provider: str) -> None:
    name = _key_name(config, provider)
    in_environment = find_api_keys(config).get(name, (None, None))[1] is KeySource.ENVIRONMENT
    if delete_api_key(name):
        terminal.say(f"Derrick no longer has an API key for {provider}.", "green")
    else:
        terminal.say(f"Derrick had no API key saved for {provider}.", "dim")
    if in_environment:
        terminal.say(f"{name} is still set in your environment, which only you can change.")


def migrate(terminal: Terminal, config: Config) -> None:
    moved = move_old_keys(config)
    if not moved:
        terminal.say("There were no API keys to move.", "dim")
        return
    terminal.say(f"Moved to your keychain: {', '.join(moved)}", "green")
    if old_key_file().exists():
        terminal.say(f"{old_key_file()} still holds other settings, which were left alone.", "dim")


async def test_providers(terminal: Terminal, config: Config, providers: list[str]) -> bool:
    """Try each provider. Returns whether all worked."""
    working = True
    for provider in providers:
        try:
            models = await try_provider(config, provider)
        except ProviderError as exc:
            terminal.say(f"✗ {provider}: {explain(exc)}", "red")
            working = False
            continue
        terminal.say(f"✓ {provider} works, with {len(models)} models", "green")
    return working
