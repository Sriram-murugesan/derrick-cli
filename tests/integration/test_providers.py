"""One set of tests that every provider must pass, using a real HTTP server.

Providers are built from config files alone, which also shows that changing provider
takes no code.
"""

import asyncio
import json
import logging
import traceback
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from derrick_engine.config import load_api_keys, load_config
from derrick_engine.contracts import (
    AssistantMessage,
    FinishReason,
    ModelRequest,
    ModelResponse,
    ModelResponseCompleted,
    ModelTextDelta,
    ProviderError,
    ProviderErrorKind,
    SystemMessage,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ToolMessage,
    UserMessage,
)
from derrick_engine.providers import ModelRouter, create_router

from tests.integration.dialects import DIALECTS, Dialect, OllamaDialect, OpenAIDialect, to_json
from tests.integration.fake_server import FakeServer, Reply

pytestmark = pytest.mark.anyio

KEY = "sk-test-secret-key"
ADD = ToolDefinition(
    name="add", description="Add", input_schema={"type": "object"}, permissions=frozenset()
)
SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}
K = ProviderErrorKind


def ask(**fields: Any) -> ModelRequest:
    return ModelRequest(model="m", messages=(UserMessage(content="hi"),)).model_copy(update=fields)


class Setup:
    def __init__(self, dialect: Dialect, server: FakeServer, directory: Path) -> None:
        self.dialect = dialect
        self.server = server
        self.directory = directory

    @asynccontextmanager
    async def router(
        self, *, attempts: int = 1, key: str | None = KEY, **settings: Any
    ) -> AsyncGenerator[ModelRouter, None]:
        merged = self.dialect.settings | settings
        merged["base_url"] = merged["base_url"].format(url=self.server.url)
        path = self.directory / "config.yaml"
        retry = {"max_attempts": attempts, "base_delay_seconds": 0}
        path.write_text(json.dumps({"providers": {"p": merged}, "retry": retry}))
        config = load_config(path)
        keys = load_api_keys(
            config,
            env_file=self.directory / "none",
            environ={"TEST_KEY": key} if key else {},
        )
        async with create_router(config, keys) as router:
            yield router

    async def run(
        self, request: ModelRequest | None = None, **options: Any
    ) -> tuple[list[str], ModelResponse]:
        texts: list[str] = []
        async with self.router(**options) as router:
            async for item in router.stream("p", request or ask()):
                if isinstance(item, ModelTextDelta):
                    texts.append(item.text)
                else:
                    assert isinstance(item, ModelResponseCompleted)
                    return texts, item.response
        raise AssertionError("no final response")

    async def fail(self, request: ModelRequest | None = None, **options: Any) -> ProviderError:
        with pytest.raises(ProviderError) as caught:
            await self.run(request, **options)
        return caught.value

    def reply(self, *replies: Reply) -> None:
        self.server.reply(self.dialect.chat_path, *replies)

    @property
    def sent(self) -> list[Any]:
        return [request.body for request in self.server.requests(self.dialect.chat_path)]


@pytest.fixture
def server() -> Iterator[FakeServer]:
    with FakeServer() as server:
        yield server


@pytest.fixture(params=DIALECTS, ids=lambda dialect: dialect.name)
def setup(request: pytest.FixtureRequest, server: FakeServer, tmp_path: Path) -> Setup:
    return Setup(request.param, server, tmp_path)


@pytest.fixture
def ollama(server: FakeServer, tmp_path: Path) -> Setup:
    return Setup(OllamaDialect(), server, tmp_path)


@pytest.fixture
def groq(server: FakeServer, tmp_path: Path) -> Setup:
    return Setup(OpenAIDialect("groq"), server, tmp_path)


@pytest.fixture
def openrouter(server: FakeServer, tmp_path: Path) -> Setup:
    return Setup(OpenAIDialect("openrouter"), server, tmp_path)


class TestEveryProvider:
    async def test_streams_text(self, setup: Setup) -> None:
        setup.reply(setup.dialect.text("Hel", "lo é"))
        texts, response = await setup.run()
        assert texts == ["Hel", "lo é"]
        assert response == ModelResponse(
            text="Hello é",
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=7, output_tokens=2),
        )

    async def test_tool_calls_come_out_the_same(self, setup: Setup) -> None:
        setup.reply(setup.dialect.tool_calls())
        _, response = await setup.run()
        assert response.finish_reason is FinishReason.TOOL_CALLS
        add, now = response.tool_calls
        assert (add.id, add.name, add.parse_arguments()) == ("a", "add", {"a": 1})
        assert (now.name, now.parse_arguments()) == ("now", {})
        assert now.id

    async def test_request_is_sent_in_full(self, setup: Setup) -> None:
        setup.dialect.describe_model(setup.server)
        setup.reply(setup.dialect.text("ok"))
        call = ToolCall(id="c1", name="add", arguments_json='{"a": 1}')
        bad = ToolCall(id="c2", name="no such.tool", arguments_json="{oops")
        await setup.run(
            ask(
                messages=(
                    SystemMessage(content="be brief"),
                    UserMessage(content="hi"),
                    AssistantMessage(tool_calls=(call, bad)),
                    ToolMessage(tool_call_id="c1", content="2"),
                    ToolMessage(tool_call_id="c2", content="error"),
                ),
                tools=(ADD,),
                temperature=0.5,
                max_output_tokens=9,
            ),
            models={"m": {"tool_calling": True}},
        )
        (body,) = setup.sent
        assert body["model"] == "m"
        assert body["tools"][0]["function"]["name"] == "add"
        roles = [message["role"] for message in body["messages"]]
        assert roles == ["system", "user", "assistant", "tool", "tool"]
        sent_call, sent_bad = (c["function"] for c in body["messages"][2]["tool_calls"])
        assert sent_call["arguments"] in ({"a": 1}, '{"a": 1}')
        # Providers would reject the model's mistakes if they were sent as they are.
        assert sent_bad["name"] == "no_such_tool"
        assert sent_bad["arguments"] in ({}, "{}")
        settings = body.get("options", body)
        assert settings["temperature"] == 0.5
        assert 9 in settings.values()

    async def test_structured_output(self, setup: Setup) -> None:
        setup.dialect.describe_model(setup.server)
        if setup.dialect.name == "groq":
            choice = {"message": {"content": "{}"}, "finish_reason": "stop"}
            setup.reply(Reply(to_json({"choices": [choice]})))
        else:
            setup.reply(setup.dialect.text("{}"))
        _, response = await setup.run(
            ask(response_schema=SCHEMA), models={"m": {"structured_output": True}}
        )
        assert response.text == "{}"
        (body,) = setup.sent
        sent = body.get("format") or body["response_format"]["json_schema"]["schema"]
        assert sent == SCHEMA

    async def test_lists_models(self, setup: Setup) -> None:
        setup.dialect.describe_model(setup.server)
        async with setup.router() as router:
            assert await router.list_models("p") == ("m",)

    @pytest.mark.parametrize(
        ("status", "kind"),
        [
            (400, K.INVALID_REQUEST),
            (401, K.AUTHENTICATION),
            (402, K.QUOTA_EXHAUSTED),
            (403, K.AUTHENTICATION),
            (404, K.INVALID_REQUEST),
            (408, K.TIMEOUT),
            (409, K.INVALID_REQUEST),
            (413, K.CONTEXT_TOO_LONG),
            (429, K.RATE_LIMITED),
            (500, K.UNAVAILABLE),
            (502, K.UNAVAILABLE),
            (503, K.UNAVAILABLE),
            (504, K.TIMEOUT),
        ],
    )
    async def test_error_statuses(self, setup: Setup, status: int, kind: ProviderErrorKind) -> None:
        setup.reply(setup.dialect.error(status, "went wrong"))
        error = await setup.fail()
        assert error.kind is kind
        assert str(status) in str(error)
        assert ("went wrong" in str(error)) == (status != 401)
        assert len(setup.sent) == 1

    @pytest.mark.parametrize(
        ("status", "message", "kind"),
        [
            (429, "You exceeded your current quota, please check your plan", K.QUOTA_EXHAUSTED),
            (429, "Rate limit exceeded: free-models-per-day", K.QUOTA_EXHAUSTED),
            (429, "Insufficient credits", K.QUOTA_EXHAUSTED),
            (429, "Too many requests, slow down", K.RATE_LIMITED),
            (
                404,
                "The model `gone` does not exist or you do not have access to it",
                K.MODEL_NOT_FOUND,
            ),
            (404, "model 'gone' not found", K.MODEL_NOT_FOUND),
            (400, "gone is not a valid model ID", K.MODEL_NOT_FOUND),
            (400, "messages must not be empty", K.INVALID_REQUEST),
            (404, "no such route", K.INVALID_REQUEST),
        ],
    )
    async def test_what_went_wrong_is_told_apart(
        self, setup: Setup, status: int, message: str, kind: ProviderErrorKind
    ) -> None:
        """A used-up allowance or a missing model won't be fixed by retrying soon."""
        setup.reply(setup.dialect.error(status, message))
        error = await setup.fail(attempts=3)
        assert error.kind is kind
        assert len(setup.sent) == (3 if kind is K.RATE_LIMITED else 1)

    async def test_certificate_failure(self, setup: Setup) -> None:
        """Speaking TLS to a server that doesn't is like a certificate it can't check."""
        setup.dialect.describe_model(setup.server)
        url = setup.server.url.replace("http://", "https://")
        base_url = setup.dialect.settings["base_url"].format(url=url)
        async with setup.router(base_url=base_url.replace("{", "{{").replace("}", "}}")) as router:
            with pytest.raises(ProviderError) as caught:
                await router.list_models("p")
        assert caught.value.kind is K.UNAVAILABLE

    async def test_error_page_instead_of_json(self, setup: Setup) -> None:
        setup.reply(Reply(b"<html>bad gateway</html>", status=502, content_type="text/html"))
        assert (await setup.fail()).kind is K.UNAVAILABLE

    async def test_retries_exactly_as_configured(self, setup: Setup) -> None:
        """If the SDK also retried, there would be more requests."""
        setup.reply(setup.dialect.error(503, "busy"))
        await setup.fail(attempts=3)
        assert len(setup.sent) == 3

    async def test_retry_can_succeed(self, setup: Setup) -> None:
        setup.reply(
            setup.dialect.error(429, "slow down", **{"Retry-After": "0"}), setup.dialect.text("ok")
        )
        _, response = await setup.run(attempts=2)
        assert response.text == "ok"

    async def test_long_retry_after_is_passed_on(self, setup: Setup) -> None:
        setup.reply(setup.dialect.error(429, "slow down", **{"Retry-After": "99"}))
        assert (await setup.fail(attempts=2)).retry_after_seconds == 99

    async def test_connection_lost_after_text(self, setup: Setup) -> None:
        setup.reply(setup.dialect.text("Hel", then="drop", done=False))
        assert (await setup.fail(attempts=3)).kind is K.UNAVAILABLE
        assert len(setup.sent) == 1  # not retried, because text was shown

    async def test_stream_that_ends_early(self, setup: Setup) -> None:
        setup.reply(setup.dialect.text("Hel", done=False))
        assert (await setup.fail()).kind is K.UNAVAILABLE

    async def test_error_in_the_middle_of_a_stream(self, setup: Setup) -> None:
        setup.reply(setup.dialect.mid_stream_error("model crashed"))
        error = await setup.fail()
        assert error.kind is K.UNAVAILABLE
        assert "model crashed" in str(error)

    @pytest.mark.parametrize("chunk", ["text", 5, None, [], {"choices": 5, "message": 5}])
    async def test_nonsense_chunks(self, setup: Setup, chunk: Any) -> None:
        setup.reply(setup.dialect.stream(chunk))
        assert (await setup.fail()).kind is K.INVALID_RESPONSE

    async def test_nonsense_bytes(self, setup: Setup) -> None:
        good = setup.dialect.stream()
        setup.reply(Reply(b"data: {oops\xff\n\n", content_type=good.content_type))
        assert (await setup.fail()).kind is K.INVALID_RESPONSE

    async def test_silence_times_out(self, setup: Setup) -> None:
        setup.reply(setup.dialect.text("Hel", then="hang", done=False))
        error = await setup.fail(timeouts={"read_seconds": 0.2})
        assert error.kind is K.TIMEOUT

    async def test_nothing_listening(self, setup: Setup) -> None:
        error = await setup.fail(base_url="http://127.0.0.1:9")
        assert error.kind is K.UNAVAILABLE

    async def test_cancellation(self, setup: Setup) -> None:
        setup.reply(setup.dialect.text("Hel", then="hang", done=False))
        started = asyncio.Event()

        async def consume() -> None:
            async with (
                setup.router() as router,
                aclosing(router.stream("p", ask())) as items,
            ):
                async for _ in items:
                    started.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    async def test_key_never_appears_in_errors_or_logs(
        self, setup: Setup, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        for reply in (
            setup.dialect.error(400, f"bad key {KEY}"),
            setup.dialect.error(401, f"bad key {KEY}"),
            setup.dialect.mid_stream_error(f"bad key {KEY}"),
            setup.dialect.stream({"choices": KEY, "message": KEY}),
        ):
            if setup.dialect.name == "ollama":  # has no key to leak
                continue
            setup.reply(reply)
            error = await setup.fail()
            assert KEY not in "".join(traceback.format_exception(error))
        assert KEY not in caplog.text

    async def test_account_identifiers_never_appear_in_errors_or_logs(
        self, setup: Setup, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        account = "org_9fake0000example0000000zz"
        for reply in (
            setup.dialect.error(429, f"Rate limit reached in organization `{account}`"),
            setup.dialect.error(400, f"bad request for {account}"),
            setup.dialect.mid_stream_error(f"failed for {account}"),
        ):
            setup.reply(reply)
            error = await setup.fail()
            assert account not in "".join(traceback.format_exception(error))
        assert account not in caplog.text


class TestHostedProviders:
    async def test_only_our_key_is_sent(self, groq: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("API_KEY", "ADMIN_KEY", "ORG_ID", "PROJECT_ID"):
            monkeypatch.setenv(f"OPENAI_{name}", "openai-private")
        monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Private: openai-private")
        monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9")
        groq.reply(groq.dialect.text("ok"))
        await groq.run()
        (request,) = groq.server.received
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert "openai-private" not in str(request.headers)

    async def test_missing_key_is_reported_by_name(self, groq: Setup) -> None:
        error = await groq.fail(key=None)
        assert error.kind is K.AUTHENTICATION
        assert "TEST_KEY is not set" in str(error)
        assert groq.server.received == []

    async def test_missing_key_does_not_stop_other_providers(self, ollama: Setup) -> None:
        ollama.reply(ollama.dialect.text("ok"))
        await ollama.run(key=None)

    @pytest.mark.parametrize("code", ["tool_use_failed", "json_validate_failed"])
    async def test_model_mistakes_are_not_blamed_on_the_request(
        self, groq: Setup, code: str
    ) -> None:
        body = {"error": {"message": "Failed to generate", "code": code}}
        groq.reply(Reply(to_json(body), status=400))
        assert (await groq.fail()).kind is K.INVALID_RESPONSE

    # What OpenRouter sends when Groq, serving the model, can't use the model's output.
    GROQ_VIA_OPENROUTER = (
        "Upstream error from Groq: Parsing failed. The model generated output that could not be "
        "parsed. Please adjust your prompt. See 'failed_generation' for more details."
    )

    @pytest.mark.parametrize(
        ("message", "raw"),
        [
            (GROQ_VIA_OPENROUTER, None),
            ("Provider returned error", '{"error": {"code": "tool_use_failed", "message": "x"}}'),
            ("Provider returned error", {"error": {"code": "json_validate_failed"}}),
            ("Provider returned error", "Failed to parse tool call arguments as JSON"),
        ],
    )
    async def test_model_mistakes_passed_on_by_openrouter_are_not_blamed_on_the_request(
        self, openrouter: Setup, message: str, raw: object
    ) -> None:
        """OpenRouter passes Groq's model mistakes on as a plain 400, so they weren't retried."""
        metadata = {"provider_name": "Groq"} | ({"raw": raw} if raw is not None else {})
        body = {"error": {"code": 400, "message": message, "metadata": metadata}}
        openrouter.reply(Reply(to_json(body), status=400))
        assert (await openrouter.fail()).kind is K.INVALID_RESPONSE

    @pytest.mark.parametrize(
        ("status", "message", "kind"),
        [
            (400, "messages: field required", K.INVALID_REQUEST),
            (400, "Provider returned error", K.INVALID_REQUEST),
            (429, "Rate limited. See 'failed_generation'", K.RATE_LIMITED),
            (401, "No auth credentials found. failed_generation", K.AUTHENTICATION),
        ],
    )
    async def test_other_openrouter_errors_keep_their_kind(
        self, openrouter: Setup, status: int, message: str, kind: K
    ) -> None:
        body = {"error": {"code": status, "message": message, "metadata": {"raw": "bad input"}}}
        openrouter.reply(Reply(to_json(body), status=status))
        assert (await openrouter.fail()).kind is kind

    @staticmethod
    def groq_limit(per: str, wait: str) -> Reply:
        """Groq's own response to a rate limit, with the organization replaced."""
        message = (
            "Rate limit reached for model `openai/gpt-oss-20b` in organization `org_test` "
            f"service tier `on_demand` on {per}: Limit 8000, Used 6983, Requested 1600. "
            f"Please try again in {wait}. Need more tokens? Upgrade to Dev Tier today at "
            "https://console.groq.com/settings/billing"
        )
        error = {"message": message, "type": "tokens", "code": "rate_limit_exceeded"}
        return Reply(to_json({"error": error}), status=429)

    async def test_minute_limit_is_waited_for_then_retried(self, groq: Setup) -> None:
        """It was taken for a used-up allowance, because of the link to the billing page."""
        groq.reply(self.groq_limit("tokens per minute (TPM)", "10ms"), groq.dialect.text("ok"))
        _, response = await groq.run(attempts=3)
        assert response.text == "ok"
        assert len(groq.sent) == 2

    async def test_retry_after_header_is_preferred(self, groq: Setup) -> None:
        limit = self.groq_limit("tokens per minute (TPM)", "4.3725s")
        limit.headers["retry-after"] = "0"
        groq.reply(limit, groq.dialect.text("ok"))
        _, response = await groq.run(attempts=2)
        assert response.text == "ok"

    async def test_day_limit_is_not_retried(self, groq: Setup) -> None:
        groq.reply(self.groq_limit("tokens per day (TPD)", "11m31.2s"))
        error = await groq.fail(attempts=5)
        assert error.kind is K.QUOTA_EXHAUSTED
        assert len(groq.sent) == 1

    async def test_groq_does_not_stream_structured_output(self, groq: Setup) -> None:
        choice = {"message": {"content": "{}"}, "finish_reason": "stop"}
        groq.reply(Reply(to_json({"choices": [choice]})))
        groq.dialect.describe_model(groq.server)
        texts, response = await groq.run(
            ask(response_schema=SCHEMA), models={"m": {"structured_output": True}}
        )
        assert (texts, response.text) == ([], "{}")
        assert "stream" not in groq.sent[0]

    async def test_error_sent_with_a_success_status(self, groq: Setup) -> None:
        groq.reply(Reply(to_json({"error": {"message": "overloaded", "code": 503}})))
        groq.dialect.describe_model(groq.server)
        error = await groq.fail(
            ask(response_schema=SCHEMA), models={"m": {"structured_output": True}}
        )
        assert error.kind is K.UNAVAILABLE
        assert "overloaded" in str(error)

    async def test_groq_rejects_tools_with_structured_output(self, groq: Setup) -> None:
        groq.dialect.describe_model(groq.server)
        error = await groq.fail(
            ask(response_schema=SCHEMA, tools=(ADD,)), models={"m": {"structured_output": True}}
        )
        assert error.kind is K.UNSUPPORTED
        assert groq.sent == []

    async def test_groq_capabilities(self, groq: Setup) -> None:
        groq.dialect.describe_model(groq.server)
        async with groq.router() as router:
            found = await router.capabilities("p", "m")
            assert (found.tool_calling, found.structured_output) == (True, False)
            assert (found.context_window, found.max_output_tokens) == (1000, 50)
            with pytest.raises(ProviderError, match="unknown model 'x'"):
                await router.capabilities("p", "x")

    async def test_openrouter_capabilities(self, openrouter: Setup) -> None:
        openrouter.dialect.describe_model(openrouter.server)
        async with openrouter.router() as router:
            found = await router.capabilities("p", "m:nitro")
            assert (found.tool_calling, found.structured_output) == (True, True)
            assert (found.context_window, found.max_output_tokens) == (1000, 50)
            with pytest.raises(ProviderError, match="unknown model 'x'"):
                await router.capabilities("p", "x")

    async def test_openrouter_must_honor_tools(self, openrouter: Setup) -> None:
        openrouter.dialect.describe_model(openrouter.server)
        openrouter.reply(openrouter.dialect.text("ok"))
        await openrouter.run(ask(tools=(ADD,)))
        assert openrouter.sent[0]["provider"] == {"require_parameters": True}

    async def test_unknown_server_needs_capabilities_in_config(
        self, server: FakeServer, tmp_path: Path
    ) -> None:
        setup = Setup(OpenAIDialect("openai_compatible"), server, tmp_path)
        assert (await setup.fail(ask(tools=(ADD,)))).kind is K.UNSUPPORTED
        assert server.received == []


class TestOllama:
    async def test_context_size_is_sent(self, ollama: Setup) -> None:
        ollama.reply(ollama.dialect.text("ok"))
        await ollama.run()
        (body,) = ollama.sent
        assert body["options"]["num_ctx"] == 1000
        assert body["truncate"] is False

    @pytest.mark.parametrize(("configured", "expected"), [(1000, 1000), (99_000, 40_000)])
    async def test_capabilities(self, ollama: Setup, configured: int, expected: int) -> None:
        ollama.dialect.describe_model(ollama.server)
        async with ollama.router(context_window=configured) as router:
            found = await router.capabilities("p", "m")
        assert found.tool_calling
        assert found.context_window == expected

    async def test_tool_results_name_their_tool(self, ollama: Setup) -> None:
        ollama.reply(ollama.dialect.text("ok"))
        call = ToolCall(id="c1", name="add", arguments_json="{}")
        result = ToolMessage(tool_call_id="c1", content="2")
        await ollama.run(ask(messages=(AssistantMessage(tool_calls=(call,)), result)))
        assert ollama.sent[0]["messages"][1]["tool_name"] == "add"

    async def test_proxy_is_not_used_for_this_machine(
        self, ollama: Setup, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        ollama.reply(ollama.dialect.text("ok"))
        await ollama.run()
