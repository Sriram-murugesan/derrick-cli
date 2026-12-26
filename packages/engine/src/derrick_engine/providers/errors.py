"""Turns provider failures into `ProviderError`."""

import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus

from derrick_engine.contracts import ProviderError, ProviderErrorKind

_MAX_DETAIL = 300
# Providers report these in different ways, so their messages are the only guide. Only used to
# decide what kind of error it is, never shown unless it is safe.
#
# A 429 means either "wait a moment" or "your allowance is used up". A limit per day is used up
# until tomorrow. A limit per minute or second passes soon, even if the message also says how to
# pay for more: Groq's ends with a link to its billing page.
_PER_DAY = re.compile(r"per[- ]?day|daily|\b[TR]PD\b", re.IGNORECASE)
_PER_MOMENT = re.compile(
    r"per[- ]?min(ute)?\b|per[- ]?sec(ond)?\b|\b[TR]P[MS]\b|try again in", re.IGNORECASE
)
_QUOTA = re.compile(r"quota|insufficient|credits?\b|billing|payment|exceeded your", re.IGNORECASE)
_LINK = re.compile(r"https?://\S+", re.IGNORECASE)
# "Please try again in 4.3725s", "in 1m30.5s" or "in 250ms", as Groq and OpenAI write it.
_TRY_AGAIN = re.compile(r"try again in ((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)", re.IGNORECASE)
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)", re.IGNORECASE)
_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
_NO_MODEL = re.compile(
    r"model\b.*\b(not found|does not exist|doesn't exist|not (a )?valid|unknown|no longer)"
    r"|(no such|unknown|invalid) model|not a valid model",
    re.IGNORECASE,
)
_TOO_LONG = re.compile(
    r"context.?(length|window|size)|maximum context|prompt is too long|too many tokens"
    r"|reduce the length",
    re.IGNORECASE,
)

# A request that is by itself over a limit per minute, which waiting can't fix. Groq and OpenAI
# send it as a 429 or a 413. Too much input can be cut down; too much expected output can't.
_REQUEST_TOO_LARGE = re.compile(r"request too large", re.IGNORECASE)
_OUTPUT_LIMIT = re.compile(r"output tokens per min|\bOTPM\b", re.IGNORECASE)
_OUTPUT_TOO_LARGE = (
    "One answer from this model may need more output than its limit per minute allows, so "
    "waiting won't help. Choose another model: derrick models use PROVIDER/MODEL"
)


def status_error(
    provider: str,
    status: int,
    detail: object = None,
    *,
    retry_after: str | None = None,
    secret: str | None = None,
) -> ProviderError:
    """Describe an HTTP error response.

    `detail` is the provider's own message, which is untrusted.
    """
    text = detail if isinstance(detail, str) else ""
    wait = parse_retry_after(retry_after)
    advice = ""
    too_large = status in (HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
    too_large = too_large and bool(_REQUEST_TOO_LARGE.search(text))
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        kind = ProviderErrorKind.AUTHENTICATION
    elif too_large and _OUTPUT_LIMIT.search(text):
        kind = ProviderErrorKind.INVALID_REQUEST
        advice = _OUTPUT_TOO_LARGE
        wait = None
    elif too_large:
        kind = ProviderErrorKind.CONTEXT_TOO_LONG
        wait = None
    elif status == HTTPStatus.PAYMENT_REQUIRED or (
        status == HTTPStatus.TOO_MANY_REQUESTS and _is_used_up(text)
    ):
        kind = ProviderErrorKind.QUOTA_EXHAUSTED
    elif status == HTTPStatus.TOO_MANY_REQUESTS:
        kind = ProviderErrorKind.RATE_LIMITED
        # A header in whole seconds can end before the limit does, while the message says to
        # the millisecond. Waiting too little only costs another refused request and wait.
        in_message = _wait_in_message(text)
        if in_message is not None and (wait is None or in_message > wait):
            wait = in_message
    elif status in (HTTPStatus.NOT_FOUND, HTTPStatus.BAD_REQUEST) and _NO_MODEL.search(text):
        kind = ProviderErrorKind.MODEL_NOT_FOUND
    elif status in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.GATEWAY_TIMEOUT):
        kind = ProviderErrorKind.TIMEOUT
    elif status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        kind = ProviderErrorKind.UNAVAILABLE
    elif status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE or (
        isinstance(detail, str) and _TOO_LONG.search(detail)
    ):
        kind = ProviderErrorKind.CONTEXT_TOO_LONG
    else:
        kind = ProviderErrorKind.INVALID_REQUEST

    message = f"{provider}: HTTP {status}"
    # Providers tend to repeat part of a rejected key, which `clean` cannot recognize.
    if status != HTTPStatus.UNAUTHORIZED and (text := clean(detail, secret)):
        message += f": {text}"
    if advice:
        message = f"{message.removesuffix('.')}. {advice}"
    return ProviderError(kind, message, retry_after_seconds=wait)


def _is_used_up(text: str) -> bool:
    """Whether a 429's message says the allowance is used up, rather than to wait a moment."""
    if _PER_DAY.search(text):
        return True
    if _PER_MOMENT.search(text):
        return False
    return bool(_QUOTA.search(_LINK.sub("", text)))


def _wait_in_message(text: str) -> float | None:
    """How long a message such as "Please try again in 1m30.5s" says to wait."""
    found = _TRY_AGAIN.search(text)
    if found is None:
        return None
    parts = _DURATION_PART.findall(found[1])
    return sum(float(number) * _SECONDS[unit.lower()] for number, unit in parts)


# Account, organization and project identifiers that providers put in their messages, such as
# Groq's "org_…" and OpenAI's "org-…", "proj_…" and "user-…". They identify the user, so they
# are never shown or logged. Only with a digit, so that words such as "user_message" are kept.
_IDENTIFIER = re.compile(
    r"\b((?:org|organization|user|proj|project|acct|account|team|workspace|ws)[-_])"
    r"(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{6,}\b",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def clean(detail: object, secret: str | None = None) -> str:
    """Make a provider's message safe to show: no API key, account identifiers or addresses,
    control characters or essays."""
    if not isinstance(detail, str):
        return ""
    if secret:
        detail = detail.replace(secret, "[redacted]")
    detail = _EMAIL.sub("[email]", _IDENTIFIER.sub(r"\1[id]", detail))
    text = "".join(c for c in " ".join(detail.split()) if c.isprintable())
    return text if len(text) <= _MAX_DETAIL else text[:_MAX_DETAIL] + "…"


def parse_retry_after(value: str | None) -> float | None:
    """Read a Retry-After header, which is either seconds or a date."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None
