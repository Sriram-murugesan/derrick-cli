"""Text from a project's files, made safe to show a model or a person."""

import json
from unicodedata import category

from derrick_engine.sandbox import remove_secrets


def untrusted(text: str, limit: int = 200) -> str:
    """Remove secrets, show control and formatting codes as escapes, and keep it short.

    Codes such as newlines and right-to-left marks could otherwise change how the text, or what
    follows it, is read.
    """
    shown = "".join(
        character
        if character == " " or not category(character).startswith(("C", "Z"))
        else f"\\u{ord(character):04x}"
        for character in remove_secrets(text)
    )
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


def quoted(text: str, limit: int = 200) -> str:
    """`untrusted`, in quotes, so it is clearly data from the project."""
    return json.dumps(untrusted(text, limit), ensure_ascii=False)
