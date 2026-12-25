"""Providers with an OpenAI-style chat completions API."""

import json
import re
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from typing import Any
from uuid import uuid4

import openai
from pydantic import BaseModel, Field, SecretStr

from derrick_engine.config import GroqSettings, OpenAICompatibleSettings, OpenRouterSettings
from derrick_engine.contracts import (
    AssistantMessage,
    FinishReason,
    Message,
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ModelResponseCompleted,
    ModelStreamItem,
    ModelTextDelta,
    ProviderError,
    ProviderErrorKind,
    SystemMessage,
    TokenUsage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from derrick_engine.providers.errors import clean, status_error
from derrick_engine.providers.history import sendable_arguments, sendable_name

# What Groq says when the model's own output can't be used, such as a tool call that isn't valid
# JSON. OpenRouter passes it on as a plain HTTP 400, with Groq's body in `metadata.raw`.
_MISTAKE_CODES = frozenset({"tool_use_failed", "json_validate_failed"})
_MISTAKE_MESSAGE = re.compile(
    r"failed_generation|model generated output that could not be parsed"
    r"|failed to parse tool call",
    re.IGNORECASE,
)


class OpenAICompatibleProvider:
    """Works with any OpenAI-style server. Subclasses handle differences."""

    max_tokens_field = "max_tokens"

    def __init__(
        self,
        name: str,
        settings: OpenAICompatibleSettings | OpenRouterSettings | GroqSettings,
        api_keys: Mapping[str, SecretStr],
    ) -> None:
        self._name = name
        self._key_env = settings.api_key_env
        self._key = api_keys.get(settings.api_key_env) if settings.api_key_env else None
        self._models: dict[str, ModelInfo] | None = None
        timeouts = settings.timeouts
        self._client = openai.AsyncOpenAI(
            base_url=settings.base_url,
            # The SDK insists on a key. Servers that don't need one ignore it.
            api_key=self._key.get_secret_value() if self._key else "none",
            timeout=openai.Timeout(timeouts.read_seconds, connect=timeouts.connect_seconds),
            max_retries=0,  # the router retries
        )
        # The SDK fills these in from OPENAI_* variables, but this isn't OpenAI. Sending
        # them would leak the user's OpenAI details to another company.
        self._client.organization = None
        self._client.project = None
        self._client.admin_api_key = None
        self._client._custom_headers = {}

    @property
    def name(self) -> str:
        return self._name

    async def aclose(self) -> None:
        await self._client.close()

    async def list_models(self) -> Sequence[str]:
        return tuple(await self._fetch_models())

    async def capabilities(self, model: str) -> ModelCapabilities:
        # There is no standard way to ask. Users can fill this in through config.
        return ModelCapabilities(streaming=True)

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelStreamItem, None]:
        self._check_request(request)
        body = self._body(request)
        collector = _Collector(self._name)
        with self._translate_errors():
            if self._should_stream(request):
                body |= {"stream": True, "stream_options": {"include_usage": True}}
                async with await self._client.post(
                    "/chat/completions",
                    body=body,
                    cast_to=object,
                    stream=True,
                    stream_cls=openai.AsyncStream[object],
                ) as chunks:
                    async for chunk in chunks:
                        if text := collector.add(chunk):
                            yield ModelTextDelta(text=text)
            else:
                collector.add(
                    await self._client.post("/chat/completions", body=body, cast_to=object)
                )
            yield ModelResponseCompleted(response=collector.finish())

    def _check_request(self, request: ModelRequest) -> None:
        """Raise `ProviderError` for a combination of features this provider lacks."""

    def _should_stream(self, request: ModelRequest) -> bool:
        return True

    def _body(self, request: ModelRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [_encode(message) for message in request.messages],
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in request.tools
            ]
        if request.response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "response",
                    "strict": True,
                    "schema": request.response_schema,
                },
            }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            body[self.max_tokens_field] = request.max_output_tokens
        return body

    async def _model_info(self, model: str) -> "ModelInfo | None":
        if self._models is None:
            self._models = await self._fetch_models()
        return self._models.get(model)

    async def _fetch_models(self) -> "dict[str, ModelInfo]":
        self._require_key()
        with self._translate_errors():
            response = await self._client.get("/models", cast_to=object)
            models = _ModelList.model_validate(response).data
        return {model.id: model for model in models}

    def _require_key(self) -> None:
        if self._key_env and not self._key:
            raise ProviderError(
                ProviderErrorKind.AUTHENTICATION, f"{self._name}: {self._key_env} is not set"
            )

    @contextmanager
    def _translate_errors(self) -> Iterator[None]:
        self._require_key()
        # `from None` keeps the SDK's errors, which can quote the key, out of tracebacks.
        try:
            yield
        except openai.APITimeoutError:
            raise ProviderError(ProviderErrorKind.TIMEOUT, f"{self._name}: timed out") from None
        except openai.APIConnectionError:
            raise ProviderError(
                ProviderErrorKind.UNAVAILABLE, f"{self._name}: connection failed"
            ) from None
        except openai.APIStatusError as exc:
            retry_after = exc.response.headers.get("retry-after")
            raise self._error(exc.status_code, exc.body, retry_after) from None
        except (openai.APIResponseValidationError, ValueError):
            raise ProviderError(
                ProviderErrorKind.INVALID_RESPONSE, f"{self._name}: unreadable response"
            ) from None
        except _BodyError as exc:
            raise self._error(None, exc.error) from None
        except openai.APIError as exc:  # sent in the middle of a stream
            raise self._error(None, exc.body) from None

    def _error(
        self, status: int | None, body: object, retry_after: str | None = None
    ) -> ProviderError:
        error = body if isinstance(body, dict) else {}
        code, message = error.get("code"), error.get("message")
        secret = self._key.get_secret_value() if self._key else None
        if _is_model_mistake(status, code, message, error.get("metadata")):
            return ProviderError(
                ProviderErrorKind.INVALID_RESPONSE,
                f"{self._name}: {clean(message, secret) or 'invalid output'}",
            )
        if status is None and isinstance(code, int):
            status = code
        if status is not None and 400 <= status <= 599:
            return status_error(self._name, status, message, retry_after=retry_after, secret=secret)
        return ProviderError(
            ProviderErrorKind.UNAVAILABLE,
            f"{self._name}: {clean(message, secret) or 'the response failed'}",
        )


def _is_model_mistake(status: int | None, code: object, message: object, metadata: object) -> bool:
    """Whether an error is the model's mistake, so worth trying again, rather than the request's.

    Groq says so with a code. Through OpenRouter, that code may be in the provider's own body,
    `metadata.raw`, or lost, leaving only Groq's message.
    """
    if code in _MISTAKE_CODES:
        return True
    if status is None and isinstance(code, int):
        status = code  # an error in the middle of a stream
    # Only a refused request can be the model's mistake: never a rate limit or a bad key.
    if status not in (None, 400, 422):
        return False
    raw = metadata.get("raw") if isinstance(metadata, dict) else None
    if isinstance(raw, str):
        with suppress(ValueError):
            raw = json.loads(raw)
    if isinstance(raw, dict):
        inner = raw.get("error", raw)
        if isinstance(inner, dict) and inner.get("code") in _MISTAKE_CODES:
            return True
    texts = (message, raw if isinstance(raw, str) else None)
    return any(isinstance(text, str) and _MISTAKE_MESSAGE.search(text) for text in texts)


def _encode(message: Message) -> dict[str, Any]:
    match message:
        case SystemMessage() | UserMessage():
            return {"role": message.role, "content": message.content}
        case ToolMessage():
            return {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "content": message.content,
            }
        case AssistantMessage(tool_calls=()):
            return {"role": "assistant", "content": message.content}
        case AssistantMessage():
            return {
                "role": "assistant",
                "content": message.content or None,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": sendable_name(call),
                            "arguments": json.dumps(sendable_arguments(call)),
                        },
                    }
                    for call in message.tool_calls
                ],
            }


# The parts of a response that Derrick uses. Unlike the SDK's types, these are validated.


class _TopProvider(BaseModel):
    max_completion_tokens: int | None = None


class ModelInfo(BaseModel):
    id: str
    context_length: int | None = None  # OpenRouter
    context_window: int | None = None  # Groq
    max_completion_tokens: int | None = None  # Groq
    supported_parameters: list[str] | None = None  # OpenRouter
    top_provider: _TopProvider | None = None  # OpenRouter


class _ModelList(BaseModel):
    data: list[ModelInfo]


class _Function(BaseModel):
    name: str | None = None
    arguments: str | None = None


class _ToolCallPart(BaseModel):
    index: int | None = None
    id: str | None = None
    function: _Function = _Function()


class _Content(BaseModel):
    content: str | None = None
    tool_calls: list[_ToolCallPart] | None = None


class _Choice(BaseModel):
    delta: _Content | None = None  # when streaming
    message: _Content | None = None  # otherwise
    finish_reason: str | None = None


class _Usage(BaseModel):
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class _Chunk(BaseModel):
    choices: list[_Choice] | None = None
    usage: _Usage | None = None
    error: Any = None


class _BodyError(Exception):
    """An error sent with a success status."""

    def __init__(self, error: object) -> None:
        super().__init__()
        self.error = error


_FINISH_REASONS = {
    "stop": FinishReason.STOP,
    "tool_calls": FinishReason.TOOL_CALLS,
    "function_call": FinishReason.TOOL_CALLS,
    "length": FinishReason.LENGTH,
    "content_filter": FinishReason.CONTENT_FILTER,
}


class _PartialCall:
    def __init__(self) -> None:
        self.id = ""
        self.name = ""
        self.arguments = ""


class _Collector:
    """Assembles a response from stream chunks, or from a single complete response."""

    def __init__(self, provider: str) -> None:
        self._provider = provider
        self._text: list[str] = []
        self._calls: dict[int, _PartialCall] = {}
        self._finish_reason: str | None = None
        self._usage: TokenUsage | None = None

    def add(self, data: object) -> str:
        """Add a chunk, returning any new text."""
        chunk = _Chunk.model_validate(data)
        if chunk.error:
            raise _BodyError(chunk.error)
        if chunk.usage:
            self._usage = TokenUsage(
                input_tokens=chunk.usage.prompt_tokens,
                output_tokens=chunk.usage.completion_tokens,
            )
        if not chunk.choices:
            return ""
        choice = chunk.choices[0]
        self._finish_reason = choice.finish_reason or self._finish_reason
        content = choice.delta or choice.message or _Content()
        for position, part in enumerate(content.tool_calls or ()):
            index = position if part.index is None else part.index
            call = self._calls.setdefault(index, _PartialCall())
            call.id = call.id or part.id or ""
            call.name = call.name or part.function.name or ""
            call.arguments += part.function.arguments or ""
        text = content.content or ""
        self._text.append(text)
        return text

    def finish(self) -> ModelResponse:
        if self._finish_reason is None:
            raise ProviderError(
                ProviderErrorKind.UNAVAILABLE, f"{self._provider}: the response was cut off"
            )
        if self._finish_reason == "error":
            raise ProviderError(
                ProviderErrorKind.UNAVAILABLE, f"{self._provider}: the response failed"
            )
        calls = tuple(
            ToolCall(
                id=call.id or f"call_{uuid4().hex}",
                name=call.name,
                # Some models send nothing for a tool without parameters.
                arguments_json=call.arguments or "{}",
            )
            for _, call in sorted(self._calls.items())
        )
        reason = _FINISH_REASONS.get(self._finish_reason, FinishReason.UNKNOWN)
        if calls and reason is FinishReason.STOP:
            reason = FinishReason.TOOL_CALLS
        return ModelResponse(
            text="".join(self._text), tool_calls=calls, finish_reason=reason, usage=self._usage
        )
