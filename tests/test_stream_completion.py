"""Require a wire-level terminal event before a streamed response succeeds."""

from collections.abc import Mapping
from json import dumps

import httpx
import pytest

from tau_agent import AgentTool, AgentToolResult, AssistantMessage, UserMessage
from tau_agent.loop import run_agent_loop
from tau_agent.types import JSONValue
from tau_ai import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    OpenAICodexConfig,
    OpenAICodexCredentials,
    OpenAICodexProvider,
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from tau_ai.provider import ModelProvider

PROTOCOLS = ["codex", "responses", "chat"]


def _provider(protocol: str, client: httpx.AsyncClient) -> ModelProvider:
    async def credentials() -> OpenAICodexCredentials:
        return OpenAICodexCredentials(access_token="test-token", account_id="test-account")

    if protocol == "codex":
        return OpenAICodexProvider(
            OpenAICodexConfig(
                credential_resolver=credentials,
                base_url="https://codex.test",
                max_retries=0,
            ),
            client=client,
        )
    return OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            api_key="test-key",
            base_url="https://provider.test/v1",
            api="openai-responses" if protocol == "responses" else "openai-completions",
            max_retries=0,
        ),
        client=client,
    )


def _sse(*chunks: Mapping[str, object] | str) -> str:
    return "".join(
        f"data: {chunk if isinstance(chunk, str) else dumps(chunk)}\n\n" for chunk in chunks
    )


def _text(protocol: str) -> dict[str, object]:
    if protocol == "chat":
        return {"choices": [{"index": 0, "delta": {"content": "Hel"}}]}
    return {"type": "response.output_text.delta", "delta": "Hel"}


def _client(body: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, text=body, headers={"content-type": "text/event-stream"}
            )
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_premature_eof_preserves_text_as_error(protocol: str) -> None:
    async with _client(_sse(_text(protocol))) as client:
        events = [
            event
            async for event in _provider(protocol, client).stream_response(
                model="test-model", system="", messages=[UserMessage(content="hi")], tools=[]
            )
        ]

    final = events[-1]
    assert isinstance(final, AssistantErrorEvent)
    assert final.error.text == "Hel"
    assert final.error.error_message == "Provider stream ended without a terminal event"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("protocol", "terminal"),
    [
        ("codex", {"type": "response.completed", "response": {"status": "completed"}}),
        ("codex", {"type": "response.done", "response": {"status": "completed"}}),
        ("responses", {"type": "response.completed", "response": {"status": "completed"}}),
        ("responses", {"type": "response.done", "response": {"status": "completed"}}),
        ("chat", {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        ("chat", "[DONE]"),
    ],
)
async def test_explicit_terminal_keeps_success(
    protocol: str, terminal: Mapping[str, object] | str
) -> None:
    async with _client(_sse(_text(protocol), terminal)) as client:
        events = [
            event
            async for event in _provider(protocol, client).stream_response(
                model="test-model", system="", messages=[UserMessage(content="hi")], tools=[]
            )
        ]

    final = events[-1]
    assert isinstance(final, AssistantDoneEvent)
    assert final.message.text == "Hel"
    assert final.reason == "stop"


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_premature_eof_does_not_execute_buffered_tools(protocol: str) -> None:
    calls: list[str] = []

    async def execute(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: object | None = None,
        on_update: object | None = None,
    ) -> AgentToolResult:
        calls.append(tool_call_id)
        return AgentToolResult(content="executed")

    tool = AgentTool(
        name="test_tool",
        label="Test tool",
        description="Record a call.",
        parameters={"type": "object", "properties": {}},
        execute_fn=execute,  # type: ignore[arg-type]
    )
    if protocol == "chat":
        body = _sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "test_tool", "arguments": "{}"},
                                }
                            ]
                        }
                    }
                ]
            },
        )
    else:
        # A finished output item is not the same as a finished response.
        body = _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "test_tool",
                    "arguments": "{}",
                },
            },
        )
    messages = [UserMessage(content="Call the test tool")]
    history: list = list(messages)
    async with _client(body) as client:
        async for _ in run_agent_loop(
            provider=_provider(protocol, client),
            model="test-model",
            system="",
            messages=history,
            tools=[tool],
            max_turns=1,
        ):
            pass

    assert calls == []
    assert isinstance(history[-1], AssistantMessage)
    assert history[-1].stop_reason == "error"
    assert history[-1].error_message == "Provider stream ended without a terminal event"
