"""First-time setup."""

import re

from derrick_engine.config import (
    Config,
    OllamaSettings,
    OpenAICompatibleSettings,
    ProviderSettings,
    add_provider,
    find_api_keys,
    key_names,
    load_config,
    set_default_model,
)
from derrick_engine.contracts import ModelRef, ProviderError, TaskOrigin
from derrick_engine.host import open_engine, try_provider
from pydantic import ValidationError

from derrick_cli.auth import explain, log_in, warn_about_old_file
from derrick_cli.models import UsageError
from derrick_cli.terminal import Terminal

_MAX_SHOWN = 30
_ANOTHER = "another"


async def set_up(terminal: Terminal) -> None:
    """Help the user choose a provider and model, and save their choice."""
    config = load_config()
    terminal.say("Welcome to Derrick.", "bold")
    terminal.say("Press Ctrl+C to stop at any time, and set up later with: derrick setup", "dim")
    warn_about_old_file(terminal, config, always=True)
    terminal.say()
    terminal.say("Which provider do you want to use?", "bold")
    found = set(find_api_keys(config))
    names = list(config.providers)
    for number, name in enumerate(names, 1):
        terminal.say(f"{number}. {name} ({_describe(config.providers[name], found)})", indent=2)
    terminal.say(f"{len(names) + 1}. Another OpenAI-compatible provider", indent=2)
    provider = _pick(terminal, [*names, _ANOTHER])
    if provider == _ANOTHER:
        provider = _add_provider(terminal, config)
        config = load_config()

    key_name = key_names(config).get(provider)
    if key_name and key_name not in find_api_keys(config):
        await log_in(terminal, config, provider)

    try:
        models = sorted(await try_provider(config, provider))
    except ProviderError as exc:
        raise UsageError(explain(exc)) from None
    if not models:
        raise UsageError(_no_models(config, provider))
    model = ModelRef(provider=provider, model=_pick_model(terminal, models))
    async with open_engine(config, TaskOrigin.CLI) as engine:
        capabilities = await engine.capabilities(model)
    set_default_model(model)
    terminal.say(f"Derrick will use {provider}/{model.model}.", "green")
    if not capabilities.tool_calling:
        terminal.say(
            "It isn't known to support tools, which Derrick needs. Try another if it fails.",
            "yellow",
        )
    terminal.say("To start, go to a project folder and run: derrick")


def _describe(settings: ProviderSettings, found: set[str]) -> str:
    if isinstance(settings, OllamaSettings):
        return "on this computer"
    name = settings.api_key_env
    if name is None:
        return settings.base_url
    return "API key found" if name in found else "needs an API key"


def _add_provider(terminal: Terminal, config: Config) -> str:
    """Ask about a provider with an OpenAI-style API, and add it to the settings."""
    while True:
        name = terminal.ask("A short name for it, such as lmstudio: ").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            terminal.say("Use lower-case letters, digits, - and _.", "yellow")
        elif name in config.providers:
            terminal.say(f"There is already a provider called {name}.", "yellow")
        else:
            break
    while True:
        url = terminal.ask("Its API address, such as https://example.com/v1: ").strip()
        needs_key = terminal.ask("Does it need an API key? (y/n): ").strip().lower() == "y"
        key_name = re.sub(r"\W", "_", name).upper() + "_API_KEY" if needs_key else None
        try:
            settings = OpenAICompatibleSettings(base_url=url, api_key_env=key_name)
        except ValidationError as exc:
            problem = exc.errors(include_url=False, include_input=False)[0]["msg"]
            terminal.say(f"That won't work: {problem}", "yellow")
            continue
        break
    add_provider(name, settings)
    terminal.say(f"Added {name}.", "green")
    return name


def _no_models(config: Config, provider: str) -> str:
    if isinstance(config.providers[provider], OllamaSettings):
        return "Ollama has no models yet. Download one first: ollama pull qwen3:4b"
    return f"{provider} offers no models"


def _pick(terminal: Terminal, choices: list[str]) -> str:
    while True:
        answer = terminal.ask("Number: ").strip()
        if answer.isdecimal() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1]
        if answer in choices:
            return answer


def _pick_model(terminal: Terminal, models: list[str]) -> str:
    """Choose from a list that can be narrowed, as some providers have hundreds."""
    shown = models
    while True:
        terminal.say("Which model?", "bold")
        for number, name in enumerate(shown[:_MAX_SHOWN], 1):
            terminal.say(f"{number}. {name}", indent=2)
        if len(shown) > _MAX_SHOWN:
            terminal.say(f"… and {len(shown) - _MAX_SHOWN} more", "dim", indent=2)
        answer = terminal.ask("Number, or part of a name to search: ").strip()
        if answer.isdecimal() and 1 <= int(answer) <= min(len(shown), _MAX_SHOWN):
            return shown[int(answer) - 1]
        if answer in models:
            return answer
        shown = [name for name in models if answer.lower() in name.lower()]
        if not shown:
            terminal.say(f"No model's name contains {answer!r}.", "yellow")
            shown = models
