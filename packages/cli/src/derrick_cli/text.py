"""Making text safe to show."""

import math
from typing import TYPE_CHECKING
from unicodedata import category

from derrick_engine.contracts import ModelCallFailed, ModelCallWaiting, ProviderErrorKind
from derrick_engine.sandbox import remove_secrets

if TYPE_CHECKING:
    from derrick_cli.terminal import Terminal

# A provider's message can be long, and only the start says what went wrong.
_MAX_REASON = 200

# Joins emoji together.
_ZERO_WIDTH_JOINER = "\N{ZERO WIDTH JOINER}"


def clean(text: str) -> str:
    """Make text safe to show.

    Text from a model or file could otherwise contain codes that control the terminal, or
    invisible characters that disguise what it says.
    """
    return "".join(
        c
        if c.isprintable() or c in "\n\t" or c == _ZERO_WIDTH_JOINER or category(c) == "Zs"
        else f"\\u{ord(c):04x}"
        for c in text.replace("\r\n", "\n")
    )


def warn_if_secret(terminal: "Terminal", text: str) -> None:
    """Derrick removes secrets from what the user says. This tells them."""
    if remove_secrets(text) != text:
        terminal.say(
            "What looked like a secret was removed from your message, so it isn't saved or sent.",
            "yellow",
        )


def trying_again(event: ModelCallFailed) -> str:
    """Say why a model call is being made again."""
    reason = event.message.strip().rstrip(".")
    if len(reason) > _MAX_REASON:
        reason = reason[: _MAX_REASON - 1].rstrip() + "…"
    if event.kind is ProviderErrorKind.CONTEXT_TOO_LONG:
        return f"That was too much for the model ({reason}). Trying again with less…"
    return f"The model's answer was unusable: {reason}. Trying again…"


def waiting(event: ModelCallWaiting) -> str:
    """Say why nothing is happening while Derrick waits to call the model again."""
    seconds = max(1, math.ceil(event.seconds))
    if event.reason is ProviderErrorKind.RATE_LIMITED:
        # Rate limits that say when they end are waited out however often they are hit, so
        # a count of attempts would only mislead.
        return f"Waiting {seconds}s for the provider's rate limit…"
    attempt = f"attempt {event.attempt}/{event.max_attempts}"
    return f"The provider didn't answer. Waiting {seconds}s to try again ({attempt})…"
