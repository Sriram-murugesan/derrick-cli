"""Each provider's wire format, so that one set of tests can run against all of them."""

import json
from typing import Any

from tests.integration.fake_server import FakeServer, Reply


def to_json(value: Any) -> bytes:
    return json.dumps(value).encode()


class Dialect:
    name: str
    settings: dict[str, Any]
    chat_path: str

    def stream(self, *chunks: Any, then: str = "finish") -> Reply:
        raise NotImplementedError

    def text(self, *parts: str, then: str = "finish", done: bool = True) -> Reply:
        raise NotImplementedError

    def tool_calls(self) -> Reply:
        """Calls add({"a": 1}) and then now({})."""
        raise NotImplementedError

    def call(self, name: str, arguments: dict[str, Any], id: str = "c") -> Reply:
        """Calls one tool."""
        raise NotImplementedError

    def error(self, status: int, message: str, **headers: str) -> Reply:
        raise NotImplementedError

    def mid_stream_error(self, message: str) -> Reply:
        raise NotImplementedError

    def describe_model(self, server: FakeServer) -> None:
        """Make the server report that model "m" supports everything it can report."""
        raise NotImplementedError


class OpenAIDialect(Dialect):
    chat_path = "/v1/chat/completions"

    def __init__(self, name: str) -> None:
        self.name = name
        self.settings = {"type": name, "base_url": "{url}/v1", "api_key_env": "TEST_KEY"}

    def stream(self, *chunks: Any, then: str = "finish") -> Reply:
        lines = [b": comment\n\n"] + [b"data: %b\n\n" % to_json(chunk) for chunk in chunks]
        if then == "finish":
            lines.append(b"data: [DONE]\n\n")
        return Reply(lines, content_type="text/event-stream", then=then)

    @staticmethod
    def chunk(finish: str | None = None, **delta: Any) -> dict[str, Any]:
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    def text(self, *parts: str, then: str = "finish", done: bool = True) -> Reply:
        chunks: list[Any] = [self.chunk(content=part) for part in parts]
        if done:
            chunks += [
                self.chunk("stop"),
                {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}},
            ]
        return self.stream(*chunks, then=then)

    def tool_calls(self) -> Reply:
        def part(index: int, arguments: str, **start: Any) -> dict[str, Any]:
            name = {"name": start.pop("name")} if "name" in start else {}
            return {"index": index, "function": name | {"arguments": arguments}, **start}

        return self.stream(
            self.chunk(tool_calls=[part(0, "", id="a", name="add")]),
            self.chunk(tool_calls=[part(0, '{"a"')]),
            self.chunk(tool_calls=[part(1, "", id="b", name="now")]),
            self.chunk(tool_calls=[part(0, ": 1}")]),
            self.chunk("tool_calls"),
        )

    def call(self, name: str, arguments: dict[str, Any], id: str = "c") -> Reply:
        start = {"index": 0, "id": id, "function": {"name": name, "arguments": ""}}
        rest = {"index": 0, "function": {"arguments": json.dumps(arguments)}}
        return self.stream(
            self.chunk(tool_calls=[start]),
            self.chunk(tool_calls=[rest]),
            self.chunk("tool_calls"),
        )

    def error(self, status: int, message: str, **headers: str) -> Reply:
        return Reply(to_json({"error": {"message": message}}), status=status, headers=headers)

    def mid_stream_error(self, message: str) -> Reply:
        return self.stream({"error": {"message": message, "code": 502}, "choices": []})

    def describe_model(self, server: FakeServer) -> None:
        model = {
            "id": "m",
            "context_length": 1000,
            "context_window": 1000,
            "supported_parameters": ["tools", "structured_outputs"],
            "top_provider": {"max_completion_tokens": 50},
            "max_completion_tokens": 50,
        }
        server.reply("/v1/models", Reply(to_json({"object": "list", "data": [model]})))


class OllamaDialect(Dialect):
    name = "ollama"
    chat_path = "/api/chat"

    def __init__(self) -> None:
        self.settings = {"type": "ollama", "base_url": "{url}", "context_window": 1000}

    def stream(self, *chunks: Any, then: str = "finish") -> Reply:
        lines = [to_json(chunk) + b"\n" for chunk in chunks]
        return Reply(lines, content_type="application/x-ndjson", then=then)

    @staticmethod
    def chunk(**message: Any) -> dict[str, Any]:
        return {"message": {"role": "assistant", "content": ""} | message, "done": False}

    DONE = {  # noqa: RUF012
        "message": {"role": "assistant", "content": ""},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 7,
        "eval_count": 2,
    }

    def text(self, *parts: str, then: str = "finish", done: bool = True) -> Reply:
        chunks = [self.chunk(content=part) for part in parts]
        return self.stream(*chunks, *([self.DONE] if done else []), then=then)

    def tool_calls(self) -> Reply:
        add = {"id": "a", "function": {"name": "add", "arguments": {"a": 1}}}
        now = {"function": {"name": "now", "arguments": {}}}  # older versions send no id
        return self.stream(self.chunk(tool_calls=[add]), self.chunk(tool_calls=[now]), self.DONE)

    def call(self, name: str, arguments: dict[str, Any], id: str = "c") -> Reply:
        tool_call = {"id": id, "function": {"name": name, "arguments": arguments}}
        return self.stream(self.chunk(tool_calls=[tool_call]), self.DONE)

    def error(self, status: int, message: str, **headers: str) -> Reply:
        return Reply(to_json({"error": message}), status=status, headers=headers)

    def mid_stream_error(self, message: str) -> Reply:
        return self.stream({"error": message})

    def describe_model(self, server: FakeServer) -> None:
        info = {"general.architecture": "x", "x.context_length": 40_000}
        server.reply(
            "/api/show",
            Reply(to_json({"capabilities": ["completion", "tools"], "model_info": info})),
        )
        server.reply("/api/tags", Reply(to_json({"models": [{"name": "m"}]})))


DIALECTS: list[Dialect] = [
    OllamaDialect(),
    OpenAIDialect("openrouter"),
    OpenAIDialect("groq"),
    OpenAIDialect("openai_compatible"),
]
