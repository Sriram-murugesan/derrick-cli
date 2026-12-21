"""The engine's single way to call models."""

import asyncio
import logging
import random
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import Self

from derrick_engine.config import CapabilityOverrides, RetrySettings
from derrick_engine.contracts import (
    ModelCapabilities,
    ModelProvider,
    ModelRequest,
    ModelResponseCompleted,
    ModelStreamItem,
    ProviderError,
    ProviderErrorKind,
)

logger = logging.getLogger(__name__)

# Limits are usually per minute, so trying again at once is pointless.
_RATE_LIMIT_PATIENCE = 10


@dataclass(frozen=True, slots=True)
class RetryWait:
    """A call failed in a way worth trying again, and the router is waiting to."""

    seconds: float
    attempt: int
    """The attempt about to be made, counting from 1."""
    max_attempts: int
    error: ProviderError
    """Why. Its message has been cleaned of secrets, but is still the provider's text."""


type OnWait = Callable[[RetryWait], None]


class ModelRouter:
    """Chooses the provider, checks the model can do what is asked, and retries.

    Use as an async context manager, or call `aclose`.
    """

    def __init__(
        self,
        providers: Iterable[ModelProvider],
        *,
        retry: RetrySettings | None = None,
        overrides: Mapping[str, Mapping[str, CapabilityOverrides]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._providers = {provider.name: provider for provider in providers}
        self._retry = retry or RetrySettings()
        self._overrides = overrides or {}
        self._sleep = sleep
        self._capabilities: dict[tuple[str, str], ModelCapabilities] = {}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        for provider in self._providers.values():
            await provider.aclose()

    @property
    def provider_names(self) -> Sequence[str]:
        return tuple(self._providers)

    async def list_models(self, provider: str) -> Sequence[str]:
        return await self._with_retries(self._provider(provider).list_models)

    async def capabilities(self, provider: str, model: str) -> ModelCapabilities:
        """What a model supports, including the user's corrections."""
        key = (provider, model)
        if key not in self._capabilities:
            adapter = self._provider(provider)
            detected = await self._with_retries(lambda: adapter.capabilities(model))
            override = self._overrides.get(provider, {}).get(model)
            changes = override.model_dump(exclude_none=True) if override else {}
            self._capabilities[key] = detected.model_copy(update=changes)
        return self._capabilities[key]

    async def stream(
        self, provider: str, request: ModelRequest, *, on_wait: OnWait | None = None
    ) -> AsyncGenerator[ModelStreamItem, None]:
        """Call a model, yielding as described by `ModelProvider.stream`.

        Failures are retried only until the first item arrives. After that, the user may
        have seen text that a second attempt would contradict. `on_wait` is told before
        each wait, so that the user isn't left wondering why nothing happens.
        """
        adapter = self._provider(provider)
        await self._check_supported(provider, request)
        attempt = 1
        while True:
            started = False
            try:
                async with aclosing(adapter.stream(request)) as items:
                    async for item in items:
                        started = True
                        yield item
                        if isinstance(item, ModelResponseCompleted):
                            return
                raise ProviderError(
                    ProviderErrorKind.INVALID_RESPONSE, f"{provider}: no complete response"
                )
            except ProviderError as exc:
                if started:
                    raise
                await self._wait_to_retry(exc, attempt, on_wait)
            attempt += 1

    def _provider(self, name: str) -> ModelProvider:
        try:
            return self._providers[name]
        except KeyError:
            known = ", ".join(self._providers) or "none"
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                f"unknown provider {name!r} (configured: {known})",
            ) from None

    async def _check_supported(self, provider: str, request: ModelRequest) -> None:
        if not request.tools and request.response_schema is None:
            return
        capabilities = await self.capabilities(provider, request.model)
        for needed, supported, feature in (
            (bool(request.tools), capabilities.tool_calling, "tool calling"),
            (
                request.response_schema is not None,
                capabilities.structured_output,
                "structured output",
            ),
        ):
            if needed and not supported:
                raise ProviderError(
                    ProviderErrorKind.UNSUPPORTED,
                    f"{provider}: {request.model} is not known to support {feature}. "
                    f"If it does, say so under this provider's `models` in the config",
                )

    async def _with_retries[T](self, call: Callable[[], Awaitable[T]]) -> T:
        attempt = 1
        while True:
            try:
                return await call()
            except ProviderError as exc:
                await self._wait_to_retry(exc, attempt)
            attempt += 1

    async def _wait_to_retry(
        self,
        error: ProviderError,
        attempt: int,
        on_wait: OnWait | None = None,
    ) -> None:
        """Sleep before the next attempt, or raise `error` if there should not be one."""
        if not error.retryable or attempt >= self._retry.max_attempts:
            raise error
        longest = self._retry.max_delay_seconds
        if error.retry_after_seconds is None:
            base = self._retry.base_delay_seconds
            if error.kind is ProviderErrorKind.RATE_LIMITED:
                base *= _RATE_LIMIT_PATIENCE
            delay = min(longest, base * 2 ** (attempt - 1))
            delay *= random.uniform(0.5, 1)  # noqa: S311 - spreads out retries
        elif error.retry_after_seconds <= longest:
            delay = error.retry_after_seconds
        else:
            raise error
        wait = RetryWait(delay, attempt + 1, self._retry.max_attempts, error)
        logger.warning(
            "%s (%s); trying again in %.1fs, attempt %d of %d",
            error,
            error.kind,
            delay,
            wait.attempt,
            wait.max_attempts,
        )
        if on_wait:
            on_wait(wait)
        await self._sleep(delay)
