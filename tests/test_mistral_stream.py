from unittest.mock import AsyncMock

import httpx
import pytest

from tau_agent import (
    AgentMessage,
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    UserMessage,
    run_agent_loop,
)
from tau_ai import MistralConversationsProvider, OpenAICompatibleConfig


async def _run_turn(ending: str) -> tuple[AssistantMessage, AsyncMock]:
    # A complete tool call can arrive before we know whether the turn succeeded.
    body = (
        'data: {"choices":[{"delta":{"content":"Reading."}}]}\n\n'
        'data: {"choices":[{"delta":{"tool_calls":[{"id":"abc123456",'
        '"function":{"name":"read","arguments":"{}"}}]}}]}\n\n' + ending
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    read = AsyncMock(return_value=AgentToolResult(content="ok", terminate=True))
    tool = AgentTool(
        name="read",
        label="Read",
        description="Read a file",
        parameters={"type": "object"},
        execute_fn=read,
    )
    messages: list[AgentMessage] = [UserMessage(content="Read the file")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = MistralConversationsProvider(
            OpenAICompatibleConfig(api_key="test-key", base_url="https://mistral.test"),
            client=client,
        )
        async for _ in run_agent_loop(
            provider=provider,
            model="devstral-medium-latest",
            system="",
            messages=messages,
            tools=[tool],
            max_turns=1,
        ):
            pass
    assistant = messages[1]
    assert isinstance(assistant, AssistantMessage)
    return assistant, read


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ending", "reason"),
    [
        ("", "finish_reason"),
        (
            'data: {"choices":[{"finish_reason":"error"}]}\n\ndata: [DONE]\n\n',
            "finish_reason was 'error'",
        ),
        (
            'data: {"error":{"message":"Generation failed"}}\n\ndata: [DONE]\n\n',
            "Generation failed",
        ),
        ('data: {"choices":[{"error":{"message":"Failed choice"}}]}\n\n', "Failed choice"),
        ('data: {"choices":\n\ndata: [DONE]\n\n', "invalid JSON"),
    ],
    ids=["early-eof", "error-finish", "stream-error", "choice-error", "invalid-json"],
)
async def test_failed_mistral_stream_does_not_run_buffered_tool(ending: str, reason: str) -> None:
    assistant, read = await _run_turn(ending)

    read.assert_not_awaited()
    assert assistant.stop_reason == "error"
    assert reason in (assistant.error_message or "")
    assert assistant.text == "Reading."
    assert not assistant.tool_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "ending",
    ["data:\n\ndata: [DONE]\n\n", 'data: {"choices":[{"finish_reason":"tool_calls"}]}\n\n'],
    ids=["done-only", "finish-reason-only"],
)
async def test_mistral_tool_call_accepts_either_completion_marker(ending: str) -> None:
    assistant, read = await _run_turn(ending)

    read.assert_awaited_once()
    assert assistant.stop_reason == "toolUse"
    assert assistant.tool_calls[0].name == "read"
