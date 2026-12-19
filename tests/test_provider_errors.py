"""Final provider errors always say what went wrong."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from tau_agent import UserMessage
from tau_agent.messages import AssistantMessage, AssistantMessageDiagnostic
from tau_ai import (
    AnthropicConfig,
    AnthropicProvider,
    AssistantErrorEvent,
    OpenAICodexConfig,
    OpenAICodexCredentials,
    OpenAICodexProvider,
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from tau_ai._provider_events import ProviderErrorEvent, ProviderEvent
from tau_ai.provider import ModelProvider
from tau_ai.provider_errors import assistant_error_text, describe_exception
from tau_ai.stream import canonicalize_provider_stream
from tau_coding.diagnostics import AgentCallDiagnosticContext, AgentCallDiagnosticLogger
from tau_coding.tui.state import TuiState


async def _codex_credentials() -> OpenAICodexCredentials:
    return OpenAICodexCredentials(access_token="access-token", account_id="account-1")


def _codex(client: httpx.AsyncClient, *, max_retries: int) -> OpenAICodexProvider:
    return OpenAICodexProvider(
        OpenAICodexConfig(
            credential_resolver=_codex_credentials,
            base_url="https://chatgpt.test/backend-api",
            provider_name="openai-codex",
            max_retries=max_retries,
            max_retry_delay_seconds=0,
        ),
        client=client,
    )


def _compatible(client: httpx.AsyncClient, *, max_retries: int) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            api_key="test-key",
            base_url="https://api.test/v1",
            provider_name="test-openai",
            max_retries=max_retries,
            max_retry_delay_seconds=0,
        ),
        client=client,
    )


def _anthropic(client: httpx.AsyncClient, *, max_retries: int) -> AnthropicProvider:
    return AnthropicProvider(
        AnthropicConfig(
            api_key="test-key",
            base_url="https://api.anthropic.test/v1",
            provider_name="anthropic",
            max_retries=max_retries,
            max_retry_delay_seconds=0,
        ),
        client=client,
    )


PROVIDERS = {
    "openai-codex": _codex,
    "test-openai": _compatible,
    "anthropic": _anthropic,
}


async def _final_error(provider: ModelProvider) -> AssistantMessage:
    events = [
        event
        async for event in provider.stream_response(
            model="test-model",
            system="You are Tau.",
            messages=[UserMessage(content="hello")],
            tools=[],
        )
    ]
    final = events[-1]
    assert isinstance(final, AssistantErrorEvent)
    return final.error


def _details(message: AssistantMessage) -> dict[str, object]:
    assert message.diagnostics
    details = message.diagnostics[0].details
    assert details is not None
    return dict(details)


def test_describe_exception_keeps_type_when_text_is_empty() -> None:
    assert describe_exception(httpx.ReadTimeout("")) == "ReadTimeout"
    assert describe_exception(httpx.ConnectError("boom")) == "ConnectError: boom"


def test_describe_exception_falls_back_to_cause_text() -> None:
    try:
        try:
            raise OSError("connection reset by peer")
        except OSError as cause:
            raise httpx.RemoteProtocolError("") from cause
    except httpx.RemoteProtocolError as exc:
        assert describe_exception(exc) == "RemoteProtocolError: OSError: connection reset by peer"


@pytest.mark.anyio
@pytest.mark.parametrize("provider_name", ["openai-codex", "test-openai", "anthropic"])
async def test_transport_error_with_empty_text_names_its_type(provider_name: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadTimeout("", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        error = await _final_error(PROVIDERS[provider_name](client, max_retries=2))

    assert len(requests) == 3
    assert error.error_message == (
        f"{provider_name} request for model test-model failed after 3 attempts: ReadTimeout"
    )
    assert _details(error) == {
        "attempts": 3,
        "error_type": "ReadTimeout",
        "error": "ReadTimeout",
    }


@pytest.mark.anyio
@pytest.mark.parametrize("provider_name", ["openai-codex", "test-openai"])
async def test_transport_error_without_retries_keeps_its_text(provider_name: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 8] nodename nor servname provided", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        error = await _final_error(PROVIDERS[provider_name](client, max_retries=0))

    assert error.error_message == (
        f"{provider_name} request for model test-model failed: "
        "ConnectError: [Errno 8] nodename nor servname provided"
    )
    assert _details(error)["error_type"] == "ConnectError"


@pytest.mark.anyio
@pytest.mark.parametrize("provider_name", ["openai-codex", "test-openai", "anthropic"])
async def test_http_error_after_retries_keeps_status_and_body(provider_name: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503, json={"error": {"message": "upstream unavailable"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        error = await _final_error(PROVIDERS[provider_name](client, max_retries=1))

    assert len(requests) == 2
    assert error.error_message == (
        f"{provider_name} request failed with status 503 for model test-model: "
        "upstream unavailable (after 2 attempts)"
    )
    details = _details(error)
    assert details["status_code"] == 503
    assert details["error_type"] == "http_status"
    assert details["attempts"] == 2


_CODEX_STREAM_ERROR = (
    'data: {"type":"response.failed","response":{"status":"failed",'
    '"error":{"code":"server_error","message":"Something broke."}}}\n\n'
)
_ANTHROPIC_STREAM_ERROR = (
    'data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider_name", "body", "expected"),
    [
        ("openai-codex", _CODEX_STREAM_ERROR, "(server_error): Something broke."),
        ("anthropic", _ANTHROPIC_STREAM_ERROR, "(overloaded_error): Overloaded"),
    ],
)
async def test_stream_error_after_retries_keeps_code_and_message(
    provider_name: str, body: str, expected: str
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        error = await _final_error(PROVIDERS[provider_name](client, max_retries=2))

    assert len(requests) == 3
    assert error.error_message == (f"{provider_name} stream error {expected} (after 3 attempts)")
    details = _details(error)
    assert details["error_type"] == "stream_error"
    assert details["attempts"] == 3


@pytest.mark.anyio
async def test_codex_stream_error_with_only_a_code_is_not_generic() -> None:
    body = 'data: {"type":"error","error":{"code":"invalid_prompt"}}\n\n'

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        error = await _final_error(_codex(client, max_retries=0))

    assert error.error_message == "openai-codex stream error: invalid_prompt"
    assert _details(error)["error_code"] == "invalid_prompt"


@pytest.mark.anyio
async def test_empty_provider_error_message_is_rebuilt_from_its_data() -> None:
    async def events() -> AsyncIterator[ProviderEvent]:
        yield ProviderErrorEvent(message="", data={"attempts": 3, "error_type": "ReadTimeout"})

    stream = canonicalize_provider_stream(events(), api="test", provider="test", model="m")
    final = [event async for event in stream][-1]

    assert isinstance(final, AssistantErrorEvent)
    assert final.error.error_message == "ReadTimeout (after 3 attempts)"


def _old_bare_error() -> AssistantMessage:
    """An error stored before provider errors carried their type."""
    return AssistantMessage(
        stop_reason="error",
        error_message="",
        diagnostics=[
            AssistantMessageDiagnostic(
                type="provider_error",
                details={"attempts": 3, "status_code": 502},
            )
        ],
    )


def test_assistant_error_text_uses_diagnostics_before_bare_error() -> None:
    assert assistant_error_text(_old_bare_error()) == "HTTP 502 (after 3 attempts)"
    assert assistant_error_text(AssistantMessage(stop_reason="error")) == "Error"


def test_tui_shows_error_from_diagnostics() -> None:
    state = TuiState()
    state.add_assistant_error(_old_bare_error())

    assert state.error == "HTTP 502 (after 3 attempts)"
    assert state.items[-1].text == "Error: HTTP 502 (after 3 attempts)"


@pytest.mark.anyio
async def test_agent_call_log_records_error_type(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        error = await _final_error(_codex(client, max_retries=2))

    logger = AgentCallDiagnosticLogger(tmp_path / "agent-calls.jsonl")
    logger.log_assistant_error(
        context=AgentCallDiagnosticContext(
            provider_name="openai-codex",
            model="test-model",
            cwd=tmp_path,
            session_id=None,
            run_id="run-1",
        ),
        phase="agent_loop",
        message=error,
    )
    entry = json.loads(logger.path.read_text().splitlines()[0])

    assert entry["error"]["message"] == (
        "openai-codex request for model test-model failed after 3 attempts: ReadTimeout"
    )
    assert entry["error"]["provider"] == {
        "attempts": 3,
        "error_type": "ReadTimeout",
        "error": "ReadTimeout",
    }
