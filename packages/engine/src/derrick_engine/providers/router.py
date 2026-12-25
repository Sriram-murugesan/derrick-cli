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
# The shortest wait for a rate limit that says when it ends, so that "try again in 0s" can't
# become a tight loop of requests.
_SHORTEST_RATE_LIMIT_WAIT = 1.0


@dataclass(frozen=True, slots=True)
class RetryWait:
    """A call failed in a way worth trying again, and the router is waiting to."""

    seconds: float
    attempt: int
    """The attempt about to be made, counting from 1. Waiting for a rate limit that says when
    it ends doesn't use up an attempt, so for those this counts every call, and may be more
    than `max_attempts`."""
    max_attempts: int
    error: ProviderError
    """Why. Its message has been cleaned of secrets, but is still the provider's text."""


type OnWait = Callable[[RetryWait], None]


@dataclass(slots=True)
class _Tries:
    """How one call has gone so far."""

    calls: int = 0
    failures: int = 0
    """Failures that use up an attempt."""
    waited: float = 0
    """Seconds spent waiting for rate limits that said when they end."""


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
        tries = _Tries()
        while True:
            started = False
            tries.calls += 1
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
                await self._wait_to_retry(exc, tries, on_wait)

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
        tries = _Tries()
        while True:
            tries.calls += 1
            try:
                return await call()
            except ProviderError as exc:
                await self._wait_to_retry(exc, tries)

    async def _wait_to_retry(
        self,
        error: ProviderError,
        tries: _Tries,
        on_wait: OnWait | None = None,
    ) -> None:
        """Sleep before the next attempt, or raise `error` if there should not be one.

        A rate limit that says when it ends, such as a limit per minute, passes if Derrick
        waits, however many times it is hit. So waiting for one doesn't use up an attempt:
        the time spent waiting for them is limited instead.
        """
        if not error.retryable:
            raise error
        longest = self._retry.max_delay_seconds
        wait = error.retry_after_seconds
        if wait is not None and wait > longest:
            raise error
        if error.kind is ProviderErrorKind.RATE_LIMITED and wait is not None:
            delay = max(_SHORTEST_RATE_LIMIT_WAIT, wait)
            if tries.waited + delay > self._retry.max_rate_limit_wait_seconds:
                raise error
            tries.waited += delay
            attempt = tries.calls + 1
            logger.warning(
                "%s (%s); waiting %.1fs for the rate limit, %.0fs of at most %.0fs",
                error,
                error.kind,
                delay,
                tries.waited,
                self._retry.max_rate_limit_wait_seconds,
            )
        else:
            tries.failures += 1
            if tries.failures >= self._retry.max_attempts:
                raise error
            if wait is None:
                base = self._retry.base_delay_seconds
                if error.kind is ProviderErrorKind.RATE_LIMITED:
                    base *= _RATE_LIMIT_PATIENCE
                delay = min(longest, base * 2 ** (tries.failures - 1))
                delay *= random.uniform(0.5, 1)  # noqa: S311 - spreads out retries
            else:
                delay = wait
            attempt = tries.failures + 1
            logger.warning(
                "%s (%s); trying again in %.1fs, attempt %d of %d",
                error,
                error.kind,
                delay,
                attempt,
                self._retry.max_attempts,
            )
        if on_wait:
            on_wait(RetryWait(delay, attempt, self._retry.max_attempts, error))
        await self._sleep(delay)
