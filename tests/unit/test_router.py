import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing

import pytest
from derrick_engine.config import CapabilityOverrides, RetrySettings
from derrick_engine.contracts import (
    FinishReason,
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ModelResponseCompleted,
    ModelStreamItem,
    ModelTextDelta,
    ProviderError,
    ProviderErrorKind,
    ToolDefinition,
    UserMessage,
)
from derrick_engine.providers import ModelRouter, RetryWait
from derrick_engine.providers.errors import clean, parse_retry_after, status_error

pytestmark = pytest.mark.anyio

DONE = ModelResponseCompleted(response=ModelResponse(finish_reason=FinishReason.STOP))
TEXT = ModelTextDelta(text="hi")
REQUEST = ModelRequest(model="m", messages=(UserMessage(content="hi"),))
TOOL = ToolDefinition(
    name="t", description="d", input_schema={"type": "object"}, permissions=frozenset()
)
UNAVAILABLE = ProviderError(ProviderErrorKind.UNAVAILABLE, "down")


class FakeProvider:
    """Plays one script per call. An exception in a script is raised."""

    name = "fake"

    def __init__(self, *scripts: Sequence[ModelStreamItem | Exception]) -> None:
        self.scripts = list(scripts)
        self.calls = 0
        self.capability_calls = 0
        self.closed_streams = 0

    async def list_models(self) -> Sequence[str]:
        return ("m",)

    async def capabilities(self, model: str) -> ModelCapabilities:
        self.capability_calls += 1
        return ModelCapabilities(context_window=100)

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelStreamItem, None]:
        self.calls += 1
        try:
            for item in self.scripts.pop(0):
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            self.closed_streams += 1

    async def aclose(self) -> None: ...


class Harness:
    def __init__(
        self,
        *scripts: Sequence[ModelStreamItem | Exception],
        override: CapabilityOverrides | None = None,
    ) -> None:
        self.provider = FakeProvider(*scripts)
        self.delays: list[float] = []
        self.router = ModelRouter(
            [self.provider],
            retry=RetrySettings(
                max_attempts=3,
                base_delay_seconds=1,
                max_delay_seconds=10,
                max_rate_limit_wait_seconds=20,
            ),
            overrides={"fake": {"m": override}} if override else None,
            sleep=self._sleep,
        )

    async def _sleep(self, seconds: float) -> None:
        self.delays.append(seconds)

    async def run(self, request: ModelRequest = REQUEST) -> list[ModelStreamItem]:
        return [item async for item in self.router.stream("fake", request)]

    async def run_watching(self) -> list[RetryWait]:
        waits: list[RetryWait] = []
        async with aclosing(self.router.stream("fake", REQUEST, on_wait=waits.append)) as items:
            async for _ in items:
                pass
        return waits


class TestRetries:
    async def test_success_needs_no_retry(self) -> None:
        harness = Harness([TEXT, DONE])
        assert await harness.run() == [TEXT, DONE]
        assert harness.delays == []

    async def test_retries_before_output_with_growing_delays(self) -> None:
        harness = Harness([UNAVAILABLE], [UNAVAILABLE], [DONE])
        assert await harness.run() == [DONE]
        first, second = harness.delays
        assert 0.5 <= first <= 1
        assert 1 <= second <= 2

    async def test_gives_up_after_the_last_attempt(self) -> None:
        harness = Harness(*[[UNAVAILABLE]] * 4)
        with pytest.raises(ProviderError, match="down"):
            await harness.run()
        assert harness.provider.calls == 3

    async def test_never_retries_after_output(self) -> None:
        harness = Harness([TEXT, UNAVAILABLE], [DONE])
        with pytest.raises(ProviderError, match="down"):
            await harness.run()
        assert harness.provider.calls == 1

    async def test_permanent_errors_are_not_retried(self) -> None:
        harness = Harness([ProviderError(ProviderErrorKind.AUTHENTICATION, "bad key")], [DONE])
        with pytest.raises(ProviderError, match="bad key"):
            await harness.run()
        assert harness.provider.calls == 1

    @pytest.mark.parametrize(("wait", "attempts"), [(7.0, 2), (11.0, 1)])
    async def test_requested_wait_is_followed_unless_too_long(
        self, wait: float, attempts: int
    ) -> None:
        error = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow", retry_after_seconds=wait)
        harness = Harness([error], [DONE])
        if attempts == 2:
            await harness.run()
            assert harness.delays == [wait]
        else:
            with pytest.raises(ProviderError, match="slow"):
                await harness.run()
        assert harness.provider.calls == attempts

    async def test_a_rate_limit_that_says_when_it_ends_doesnt_use_up_attempts(self) -> None:
        """Planning on Groq's free tier hit its limit per minute more often than there were
        attempts, and gave up, though waiting would have worked."""
        minute = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow", retry_after_seconds=4)
        harness = Harness(*[[minute]] * 4, [DONE])
        assert await harness.run() == [DONE]
        assert harness.delays == [4, 4, 4, 4]
        assert harness.provider.calls == 5

    async def test_waiting_for_rate_limits_is_limited_in_total(self) -> None:
        minute = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow", retry_after_seconds=8)
        harness = Harness(*[[minute]] * 3, [DONE])
        with pytest.raises(ProviderError, match="slow"):
            await harness.run()
        # 8 + 8 is within the 20 seconds allowed; another 8 isn't.
        assert harness.delays == [8, 8]
        assert harness.provider.calls == 3

    async def test_a_rate_limit_wait_is_never_too_short(self) -> None:
        """So that "try again in 0s" can't become a tight loop of requests."""
        now = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow", retry_after_seconds=0)
        harness = Harness([now], [now], [DONE])
        await harness.run()
        assert harness.delays == [1, 1]

    async def test_other_failures_still_use_up_attempts_between_rate_limits(self) -> None:
        minute = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow", retry_after_seconds=1)
        harness = Harness([UNAVAILABLE], [minute], [UNAVAILABLE], [minute], [UNAVAILABLE], [DONE])
        with pytest.raises(ProviderError, match="down"):
            await harness.run()
        assert harness.provider.calls == 5

    async def test_a_rate_limit_without_a_wait_uses_up_attempts(self) -> None:
        unknown = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow")
        harness = Harness(*[[unknown]] * 3, [DONE])
        with pytest.raises(ProviderError, match="slow"):
            await harness.run()
        assert harness.provider.calls == 3

    async def test_rate_limits_need_more_patience(self) -> None:
        harness = Harness([ProviderError(ProviderErrorKind.RATE_LIMITED, "slow")], [DONE])
        await harness.run()
        assert 5 <= harness.delays[0] <= 10

    async def test_bugs_are_not_hidden(self) -> None:
        with pytest.raises(ZeroDivisionError):
            await Harness([ZeroDivisionError()], [DONE]).run()


class TestWaitsAreReported:
    """So the user isn't left wondering why nothing happens, and the log says why."""

    async def test_each_wait_is_reported_before_it(self) -> None:
        slow = ProviderError(ProviderErrorKind.RATE_LIMITED, "slow", retry_after_seconds=7)
        harness = Harness([slow], [UNAVAILABLE], [DONE])
        waits = await harness.run_watching()
        # The rate limit's wait didn't use up an attempt, so the failure after it is the first.
        assert [(w.seconds, w.attempt, w.max_attempts, w.error) for w in waits] == [
            (7, 2, 3, slow),
            (harness.delays[1], 2, 3, UNAVAILABLE),
        ]

    async def test_nothing_is_reported_without_a_wait(self) -> None:
        harness = Harness([ProviderError(ProviderErrorKind.AUTHENTICATION, "bad key")])
        waits: list[RetryWait] = []
        with pytest.raises(ProviderError):
            async for _ in harness.router.stream("fake", REQUEST, on_wait=waits.append):
                pass
        assert waits == []

    async def test_each_retry_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        slow = ProviderError(ProviderErrorKind.RATE_LIMITED, "fake: slow", retry_after_seconds=7)
        with caplog.at_level(logging.WARNING, logger="derrick_engine.providers.router"):
            await Harness([slow], [DONE]).run()
        (record,) = caplog.records
        assert record.getMessage() == (
            "fake: slow (rate_limited); waiting 7.0s for the rate limit, 7s of at most 20s"
        )

    async def test_other_retries_are_logged_with_the_attempt(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="derrick_engine.providers.router"):
            await Harness([UNAVAILABLE], [DONE]).run()
        (record,) = caplog.records
        assert record.getMessage().startswith("down (unavailable); trying again in ")
        assert record.getMessage().endswith(", attempt 2 of 3")

    async def test_the_last_failure_is_not_logged_as_a_retry(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        logged = caplog.at_level(logging.WARNING, logger="derrick_engine.providers.router")
        with logged, pytest.raises(ProviderError):
            await Harness(*[[UNAVAILABLE]] * 3).run()
        assert len(caplog.records) == 2


class TestStream:
    async def test_stopping_early_closes_the_provider_stream(self) -> None:
        harness = Harness([TEXT, TEXT, DONE])
        async with aclosing(harness.router.stream("fake", REQUEST)) as items:
            await anext(items)
        assert harness.provider.closed_streams == 1

    async def test_missing_final_response_is_an_error(self) -> None:
        with pytest.raises(ProviderError, match="no complete response"):
            await Harness([TEXT]).run()

    async def test_unknown_provider(self) -> None:
        with pytest.raises(ProviderError, match=r"unknown provider 'x' \(configured: fake\)"):
            await Harness().router.list_models("x")


class TestCapabilities:
    @pytest.mark.parametrize(
        ("change", "feature"),
        [
            ({"tools": (TOOL,)}, "tool calling"),
            ({"response_schema": {"type": "object"}}, "structured output"),
        ],
    )
    async def test_unsupported_features_fail_before_sending(
        self, change: dict[str, object], feature: str
    ) -> None:
        harness = Harness([DONE])
        with pytest.raises(ProviderError, match=feature) as caught:
            await harness.run(REQUEST.model_copy(update=change))
        assert caught.value.kind is ProviderErrorKind.UNSUPPORTED
        assert harness.provider.calls == 0

    async def test_user_can_correct_them(self) -> None:
        harness = Harness([DONE], override=CapabilityOverrides(tool_calling=True))
        await harness.run(REQUEST.model_copy(update={"tools": (TOOL,)}))
        capabilities = await harness.router.capabilities("fake", "m")
        assert capabilities == ModelCapabilities(tool_calling=True, context_window=100)
        assert harness.provider.capability_calls == 1  # cached

    async def test_not_looked_up_unless_needed(self) -> None:
        harness = Harness([DONE])
        await harness.run()
        assert harness.provider.capability_calls == 0


class TestErrors:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, None),
            ("", None),
            ("5", 5.0),
            ("1.5", 1.5),
            ("-3", 0.0),
            ("inf", None),
            ("nan", None),
            ("soon", None),
            ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),
            ("Wed, 21 Oct 2015 07:28:00 -0000", 0.0),
        ],
    )
    async def test_retry_after(self, value: str | None, expected: float | None) -> None:
        assert parse_retry_after(value) == expected

    async def test_detail_is_made_safe(self) -> None:
        assert clean("bad key sk-1!\n\x1b[31mred", "sk-1") == "bad key [redacted]! [31mred"
        assert len(clean("x" * 5000)) == 301
        assert clean({"not": "text"}) == ""

    @pytest.mark.parametrize(
        ("detail", "shown"),
        [
            (
                "Rate limit reached for model `openai/gpt-oss-20b` in organization "
                "`org_9fake0000example0000000zz` service tier `on_demand`",
                "in organization `org_[id]` service tier",
            ),
            ("You exceeded your quota in org-a1B2c3D4e5F6g7H8i9J0k1L2", "in org-[id]"),
            ("project proj_Ab12Cd34Ef56Gh78 is over budget", "project proj_[id] is"),
            ("user-x9Y8w7V6u5T4 has no access", "user-[id] has"),
            ("contact owner@example.com to raise it", "contact [email] to"),
        ],
    )
    async def test_account_identifiers_are_removed(self, detail: str, shown: str) -> None:
        for text in (clean(detail), str(status_error("groq", 429, detail))):
            assert shown in text
        assert "9fake0000example0000000zz" not in str(status_error("groq", 429, detail))

    async def test_ordinary_words_are_kept(self) -> None:
        detail = "user_message is too long for organization settings; see project-docs"
        assert clean(detail) == detail

    async def test_identifiers_dont_change_what_kind_of_error_it_is(self) -> None:
        detail = (
            "Rate limit reached for model `m` in organization `org_9fake0000example0000000zz` "
            "on tokens per minute (TPM): Limit 8000. Please try again in 17.0025s."
        )
        error = status_error("groq", 429, detail)
        assert error.kind is ProviderErrorKind.RATE_LIMITED
        assert error.retry_after_seconds == pytest.approx(17.0025)

    async def test_rejected_key_detail_is_dropped(self) -> None:
        assert str(status_error("p", 401, "Incorrect key sk-...abc")) == "p: HTTP 401"


# Real messages, with the organization replaced.
OPENAI_REQUEST_TOO_LARGE = (
    "Request too large for gpt-4o in organization org-test on tokens per min (TPM): Limit 30000, "
    "Requested 41257. The input or output tokens must be reduced in order to run successfully."
)
GROQ_OUTPUT_TOO_LARGE = (
    "Request too large for model `qwen/qwen3.8-27b` in organization `org_test` service tier "
    "`on_demand` on output tokens per minute (OTPM): Limit 1000, Requested 1172. The request's "
    "expected output tokens exceed the enforced limit; reduce max_tokens (or the request's "
    "expected output) and try again. Need more tokens? Upgrade to Dev Tier today at "
    "https://console.groq.com/settings/billing"
)


@pytest.mark.parametrize(
    ("status", "detail", "too_long"),
    [
        (413, None, True),
        (413, "Request too large for model", True),
        (400, "This endpoint's maximum context length is 131072 tokens", True),
        (400, "the input length exceeds the context length", True),
        (400, "Please reduce the length of the messages or completion", True),
        (400, "invalid model", False),
        (400, {"odd": 1}, False),
        (429, "too many tokens per minute", False),
        # A request over a limit per minute by itself: waiting won't help, a shorter one may.
        (429, OPENAI_REQUEST_TOO_LARGE, True),
        (429, GROQ_OUTPUT_TOO_LARGE, False),
    ],
)
def test_too_long(status: int, detail: object, too_long: bool) -> None:
    kind = status_error("p", status, detail).kind
    assert (kind is ProviderErrorKind.CONTEXT_TOO_LONG) is too_long


@pytest.mark.parametrize("status", [413, 429])
def test_too_much_output_for_the_limit_is_not_waited_for(status: int) -> None:
    error = status_error("groq", status, GROQ_OUTPUT_TOO_LARGE, retry_after="2")
    assert error.kind is ProviderErrorKind.INVALID_REQUEST
    assert error.retry_after_seconds is None
    assert str(error).endswith(
        "so waiting won't help. Choose another model: derrick models use PROVIDER/MODEL"
    )


# Real messages, with the organization replaced. A limit per minute ends with a link to Groq's
# billing page, which must not make it look like an allowance that is used up.
GROQ_TPM = (
    "Rate limit reached for model `openai/gpt-oss-20b` in organization `org_test` service tier "
    "`on_demand` on tokens per minute (TPM): Limit 8000, Used 6983, Requested 1600. Please try "
    "again in 4.3725s. Need more tokens? Upgrade to Dev Tier today at "
    "https://console.groq.com/settings/billing"
)
GROQ_RPM = (
    "Rate limit reached for model `llama-3.1-8b-instant` in organization `org_test` service tier "
    "`on_demand` on requests per minute (RPM): Limit 30, Used 30, Requested 1. Please try again "
    "in 2s. Need more requests? Upgrade to Dev Tier today at https://console.groq.com/settings/billing"
)
GROQ_TPD = (
    "Rate limit reached for model `openai/gpt-oss-20b` in organization `org_test` service tier "
    "`on_demand` on tokens per day (TPD): Limit 200000, Used 199500, Requested 1600. Please try "
    "again in 11m31.2s. Need more tokens? Upgrade to Dev Tier today at "
    "https://console.groq.com/settings/billing"
)
GROQ_RPD = (
    "Rate limit reached for model `openai/gpt-oss-20b` in organization `org_test` service tier "
    "`on_demand` on requests per day (RPD): Limit 1000, Used 1000, Requested 1. Please try again "
    "in 1m26.4s."
)
OPENAI_TPM = (
    "Rate limit reached for gpt-4o in organization org-test on tokens per min (TPM): Limit 30000, "
    "Used 29500, Requested 900. Please try again in 800ms. Visit "
    "https://platform.openai.com/account/rate-limits to learn more."
)
OPENAI_QUOTA = (
    "You exceeded your current quota, please check your plan and billing details. For more "
    "information on this error, read the docs: "
    "https://platform.openai.com/docs/guides/error-codes/api-errors."
)


class TestRateLimitOrQuota:
    """A 429 is either a short wait, which is retried, or a used-up allowance, which isn't."""

    @pytest.mark.parametrize(
        ("detail", "kind"),
        [
            (GROQ_TPM, ProviderErrorKind.RATE_LIMITED),
            (GROQ_RPM, ProviderErrorKind.RATE_LIMITED),
            (OPENAI_TPM, ProviderErrorKind.RATE_LIMITED),
            ("Rate limit exceeded: free-models-per-min.", ProviderErrorKind.RATE_LIMITED),
            ("Too many requests per second", ProviderErrorKind.RATE_LIMITED),
            ("Too many requests, slow down", ProviderErrorKind.RATE_LIMITED),
            ("See https://example.com/billing/limits", ProviderErrorKind.RATE_LIMITED),
            (None, ProviderErrorKind.RATE_LIMITED),
            ({"not": "text"}, ProviderErrorKind.RATE_LIMITED),
            (GROQ_TPD, ProviderErrorKind.QUOTA_EXHAUSTED),
            (GROQ_RPD, ProviderErrorKind.QUOTA_EXHAUSTED),
            (OPENAI_QUOTA, ProviderErrorKind.QUOTA_EXHAUSTED),
            ("Rate limit exceeded: free-models-per-day", ProviderErrorKind.QUOTA_EXHAUSTED),
            ("Daily limit reached", ProviderErrorKind.QUOTA_EXHAUSTED),
            ("Insufficient credits", ProviderErrorKind.QUOTA_EXHAUSTED),
            ("Payment required to continue", ProviderErrorKind.QUOTA_EXHAUSTED),
        ],
    )
    def test_kind(self, detail: object, kind: ProviderErrorKind) -> None:
        error = status_error("groq", 429, detail)
        assert error.kind is kind
        assert error.retryable is (kind is ProviderErrorKind.RATE_LIMITED)

    @pytest.mark.parametrize("detail", ["slow down", GROQ_TPM, None])
    def test_402_is_always_used_up(self, detail: object) -> None:
        assert status_error("p", 402, detail).kind is ProviderErrorKind.QUOTA_EXHAUSTED

    @pytest.mark.parametrize(
        ("detail", "seconds"),
        [
            (GROQ_TPM, 4.3725),
            (GROQ_RPM, 2.0),
            (OPENAI_TPM, 0.8),
            ("Please try again in 1m30.5s.", 90.5),
            ("Please try again in 1h2m3s", 3723.0),
            ("Please TRY AGAIN IN 0s", 0.0),
            ("try again in a moment", None),
            ("try again later", None),
            ("slow down", None),
        ],
    )
    def test_wait_from_the_message(self, detail: str, seconds: float | None) -> None:
        assert status_error("groq", 429, detail).retry_after_seconds == pytest.approx(seconds)

    @pytest.mark.parametrize(("header", "seconds"), [("7", 7), ("4", 4.3725), (None, 4.3725)])
    def test_the_longer_of_the_header_and_the_message_is_used(
        self, header: str | None, seconds: float
    ) -> None:
        """A header in whole seconds can end before the limit does."""
        wait = status_error("groq", 429, GROQ_TPM, retry_after=header).retry_after_seconds
        assert wait == pytest.approx(seconds)

    async def test_groq_minute_limit_hit_again_and_again_is_waited_out(self) -> None:
        harness = Harness(*[[status_error("groq", 429, GROQ_TPM)]] * 4, [DONE])
        assert await harness.run() == [DONE]
        assert harness.delays == [pytest.approx(4.3725)] * 4

    def test_wait_in_a_used_up_message_is_ignored(self) -> None:
        """Tomorrow is too long to wait, and retrying wouldn't help."""
        assert status_error("groq", 429, GROQ_TPD).retry_after_seconds is None

    def test_other_statuses_ignore_the_message(self) -> None:
        assert status_error("p", 503, "Please try again in 2s").retry_after_seconds is None

    async def test_groq_minute_limit_is_retried_after_the_wait(self) -> None:
        harness = Harness([status_error("groq", 429, GROQ_TPM)], [DONE])
        assert await harness.run() == [DONE]
        assert harness.delays == [pytest.approx(4.3725)]

    async def test_groq_day_limit_is_not_retried(self) -> None:
        harness = Harness([status_error("groq", 429, GROQ_TPD)], [DONE])
        with pytest.raises(ProviderError) as caught:
            await harness.run()
        assert caught.value.kind is ProviderErrorKind.QUOTA_EXHAUSTED
        assert harness.provider.calls == 1
        assert harness.delays == []

    async def test_a_request_too_large_for_the_output_limit_is_not_retried(self) -> None:
        harness = Harness([status_error("groq", 429, GROQ_OUTPUT_TOO_LARGE)], [DONE])
        with pytest.raises(ProviderError) as caught:
            await harness.run()
        assert caught.value.kind is ProviderErrorKind.INVALID_REQUEST
        assert harness.provider.calls == 1
        assert harness.delays == []

    async def test_a_wait_longer_than_allowed_is_not_retried(self) -> None:
        harness = Harness([status_error("groq", 429, "Please try again in 2m")], [DONE])
        with pytest.raises(ProviderError) as caught:
            await harness.run()
        assert caught.value.retry_after_seconds == 120
        assert harness.provider.calls == 1
