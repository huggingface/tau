"""OpenAI Codex subscription Responses provider."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from json import JSONDecodeError, dumps, loads
from platform import machine, release, system
from typing import Any, Literal, cast

import httpx

from tau_agent.messages import (
    AgentMessage,
    AssistantMessage,
    CustomMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    assistant_content,
)
from tau_agent.tools import AgentTool, ToolCall
from tau_agent.types import JSONValue
from tau_ai._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderThinkingDeltaEvent,
    ProviderToolCallEvent,
)
from tau_ai.content import (
    NON_VISION_TOOL_IMAGE_PLACEHOLDER,
    NON_VISION_USER_IMAGE_PLACEHOLDER,
    text_and_images,
)
from tau_ai.env import (
    DEFAULT_OPENAI_COMPATIBLE_MAX_RETRIES,
    DEFAULT_OPENAI_COMPATIBLE_MAX_RETRY_DELAY_SECONDS,
    DEFAULT_OPENAI_COMPATIBLE_TIMEOUT_SECONDS,
)
from tau_ai.events import AssistantMessageEvent
from tau_ai.http import create_async_client
from tau_ai.model_catalog import RuntimeModel, RuntimeModelCatalog, RuntimeThinkingLevel
from tau_ai.model_limits import RuntimeModelLimits
from tau_ai.openai_cache import openai_prompt_cache_key
from tau_ai.provider import CancellationToken
from tau_ai.provider_errors import (
    provider_exception_error_event,
    provider_http_error_event,
    provider_stream_error_event,
    with_attempts,
)
from tau_ai.retry import (
    RETRYABLE_TRANSPORT_ERRORS,
    provider_retry_event,
    retry_delay_seconds,
    wait_for_retry,
)
from tau_ai.stream import canonicalize_provider_stream

DEFAULT_OPENAI_CODEX_BASE_URL = "https://chatgpt.com/backend-api"
DEFAULT_OPENAI_CODEX_CLIENT_VERSION = "0.153.4"


@dataclass(frozen=True, slots=True)
class OpenAICodexCredentials:
    """Bearer token and account id required by ChatGPT Codex Responses."""

    access_token: str
    account_id: str


type OpenAICodexCredentialResolver = Callable[[], Awaitable[OpenAICodexCredentials]]
type OpenAICodexCredentialRefresher = Callable[
    [OpenAICodexCredentials], Awaitable[OpenAICodexCredentials | None]
]
type OpenAICodexClientVersionResolver = Callable[[], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class OpenAICodexConfig:
    """Configuration for the OpenAI Codex subscription Responses endpoint."""

    credential_resolver: OpenAICodexCredentialResolver
    # Called after an HTTP 401 with the credentials the server rejected. It
    # returns credentials to retry with, or ``None`` when nothing can be
    # refreshed and the 401 should surface as is. A request retries this way
    # at most once. The server can revoke a session before its stored expiry,
    # so a 401 is the only reliable signal that the access token is dead.
    credential_refresher: OpenAICodexCredentialRefresher | None = None
    base_url: str = DEFAULT_OPENAI_CODEX_BASE_URL
    headers: Mapping[str, str] | None = None
    timeout_seconds: float = DEFAULT_OPENAI_COMPATIBLE_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_OPENAI_COMPATIBLE_MAX_RETRIES
    max_retry_delay_seconds: float = DEFAULT_OPENAI_COMPATIBLE_MAX_RETRY_DELAY_SECONDS
    originator: str = "tau"
    reasoning_effort: str | None = None
    reasoning_summary: str = "auto"
    supports_images: bool = False
    provider_name: str = "OpenAI Codex"
    # The endpoint requires an official Codex compatibility version and filters
    # newer models from older clients. Tau resolves the latest release at runtime;
    # this bundled value remains the offline/error fallback.
    client_version: str = DEFAULT_OPENAI_CODEX_CLIENT_VERSION
    client_version_resolver: OpenAICodexClientVersionResolver | None = None
    model_catalog_timeout_seconds: float = 5.0


class OpenAICodexProvider:
    """Provider adapter for ChatGPT subscription Codex Responses over SSE."""

    def __init__(
        self,
        config: OpenAICodexConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._client = client
        self._owns_client = client is None
        self._discovered_model_catalog: RuntimeModelCatalog | None = None
        self._discovered_model_limits: dict[str, RuntimeModelLimits] | None = None
        self._account_id: str | None = None

    @property
    def account_id(self) -> str | None:
        """Return the account associated with the latest catalog request."""
        return self._account_id

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this provider created it."""
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def discover_models(self) -> RuntimeModelCatalog:
        """Discover the authenticated account's selectable Codex models."""
        await self._ensure_model_catalog()
        assert self._discovered_model_catalog is not None
        return self._discovered_model_catalog

    async def discover_model_limits(self, model: str) -> RuntimeModelLimits | None:
        """Discover model limits from the authenticated Codex model catalog."""
        await self._ensure_model_catalog()
        assert self._discovered_model_limits is not None
        return self._discovered_model_limits.get(model)

    async def _ensure_model_catalog(self) -> None:
        if self._discovered_model_catalog is not None:
            return
        payload = await self._fetch_model_catalog()
        self._discovered_model_catalog = _parse_codex_model_catalog(payload)
        self._discovered_model_limits = _parse_codex_model_limits(payload)

    async def _fetch_model_catalog(self) -> object:
        client = self._get_client()
        credentials = await self._config.credential_resolver()
        client_version = (
            await self._config.client_version_resolver()
            if self._config.client_version_resolver is not None
            else self._config.client_version
        )
        response = await self._get_model_catalog(client, credentials, client_version)
        if response.status_code == 401:
            refreshed = await self._refresh_rejected_credentials(credentials)
            if refreshed is not None:
                credentials = refreshed
                response = await self._get_model_catalog(client, credentials, client_version)
        response.raise_for_status()
        return response.json()

    async def _get_model_catalog(
        self,
        client: httpx.AsyncClient,
        credentials: OpenAICodexCredentials,
        client_version: str,
    ) -> httpx.Response:
        self._account_id = credentials.account_id
        headers = _build_codex_headers(
            self._config.headers,
            access_token=credentials.access_token,
            account_id=credentials.account_id,
            originator=self._config.originator,
        )
        headers["accept"] = "application/json"
        headers.pop("content-type", None)
        return await client.get(
            _resolve_codex_models_url(self._config.base_url),
            params={"client_version": client_version},
            headers=headers,
            timeout=self._config.model_catalog_timeout_seconds,
        )

    async def _refresh_rejected_credentials(
        self,
        rejected: OpenAICodexCredentials,
    ) -> OpenAICodexCredentials | None:
        if self._config.credential_refresher is None:
            return None
        return await self._config.credential_refresher(rejected)

    def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list[AgentMessage],
        tools: list[AgentTool],
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[AssistantMessageEvent]:
        """Stream one response as Pi-compatible assistant message events."""
        raw = self._stream_provider_events(
            model=model,
            system=system,
            messages=messages,
            tools=tools,
            signal=signal,
            session_id=session_id,
        )
        return canonicalize_provider_stream(
            raw, api="openai-codex-responses", provider="openai-codex", model=model
        )

    def _stream_provider_events(
        self,
        *,
        model: str,
        system: str,
        messages: list[AgentMessage],
        tools: list[AgentTool],
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        """Stream one Codex Responses request as provider-neutral events."""

        async def iterator() -> AsyncIterator[ProviderEvent]:
            client = self._get_client()
            cache_key = openai_prompt_cache_key(session_id)
            payload = _build_codex_payload(
                model=model,
                system=system,
                messages=messages,
                tools=tools,
                reasoning_effort=self._config.reasoning_effort,
                reasoning_summary=self._config.reasoning_summary,
                supports_images=self._config.supports_images,
                prompt_cache_key=cache_key,
            )
            url = _resolve_codex_url(self._config.base_url)

            attempt = 0
            # A 401 gets one credential refresh and one retry per request.
            # The refresh does not spend the transient-retry budget, and a
            # second 401 surfaces as an error rather than looping.
            unauthorized_refreshed = False
            auth_retries = 0
            retry_credentials: OpenAICodexCredentials | None = None
            while True:
                emitted_content = False
                emitted_thinking = False
                try:
                    if retry_credentials is not None:
                        credentials = retry_credentials
                        retry_credentials = None
                    else:
                        credentials = await self._config.credential_resolver()
                    headers = _build_codex_headers(
                        self._config.headers,
                        access_token=credentials.access_token,
                        account_id=credentials.account_id,
                        originator=self._config.originator,
                        session_id=cache_key,
                    )
                    async with client.stream(
                        "POST",
                        url,
                        json=payload,
                        headers=headers,
                    ) as response:
                        if response.status_code >= 400:
                            body = await response.aread()
                            body_text = body.decode(errors="replace")
                            if response.status_code == 401 and not unauthorized_refreshed:
                                # Set only once the refresher returns: if it
                                # hits a transport error, the bounded network
                                # retry below may reach this point again.
                                retry_credentials = await self._refresh_rejected_credentials(
                                    credentials
                                )
                                unauthorized_refreshed = True
                                if retry_credentials is not None:
                                    auth_retries += 1
                                    continue
                            if self._should_retry(
                                attempt,
                                status_code=response.status_code,
                                body=body_text,
                            ):
                                delay = retry_delay_seconds(
                                    attempt,
                                    max_delay_seconds=self._config.max_retry_delay_seconds,
                                )
                                yield provider_retry_event(
                                    attempt=attempt,
                                    max_retries=self._config.max_retries,
                                    delay_seconds=delay,
                                    reason=f"HTTP {response.status_code}",
                                    data={
                                        "status_code": response.status_code,
                                        "body": body_text,
                                    },
                                )
                                attempt += 1
                                if not await wait_for_retry(delay, signal=signal):
                                    return
                                continue
                            yield provider_http_error_event(
                                provider_name=self._config.provider_name,
                                status_code=response.status_code,
                                body=body_text,
                                attempts=attempt + 1 + auth_retries,
                                model=model,
                            )
                            return

                        yield ProviderResponseStartEvent(model=model)
                        stream_error: dict[str, JSONValue] | None = None
                        async for event in _codex_provider_events(
                            response,
                            signal=signal,
                            provider_name=self._config.provider_name,
                        ):
                            if isinstance(
                                event,
                                ProviderTextDeltaEvent | ProviderToolCallEvent,
                            ):
                                emitted_content = True
                            elif isinstance(event, ProviderThinkingDeltaEvent):
                                emitted_thinking = True
                            if (
                                isinstance(event, ProviderErrorEvent)
                                and not emitted_content
                                and not emitted_thinking
                                and self._should_retry(attempt)
                                and _retryable_stream_error_event(event)
                            ):
                                stream_error = _stream_error_event_data(event)
                                break
                            if isinstance(event, ProviderErrorEvent):
                                event = with_attempts(event, attempt + 1)
                            yield event
                        if stream_error is None:
                            return
                        code, _message = _stream_error_details(stream_error)
                        delay = retry_delay_seconds(
                            attempt,
                            max_delay_seconds=self._config.max_retry_delay_seconds,
                        )
                        yield provider_retry_event(
                            attempt=attempt,
                            max_retries=self._config.max_retries,
                            delay_seconds=delay,
                            reason=f"stream error ({code or 'unknown'})",
                            data={"event": stream_error},
                        )
                        attempt += 1
                        if not await wait_for_retry(delay, signal=signal):
                            return
                        continue
                except RETRYABLE_TRANSPORT_ERRORS as exc:
                    if not emitted_content and self._should_retry(attempt):
                        delay = retry_delay_seconds(
                            attempt,
                            max_delay_seconds=self._config.max_retry_delay_seconds,
                        )
                        yield provider_retry_event(
                            attempt=attempt,
                            max_retries=self._config.max_retries,
                            delay_seconds=delay,
                            reason="network error",
                            data={
                                "error": str(exc),
                                "error_type": type(exc).__name__,
                            },
                        )
                        attempt += 1
                        if not await wait_for_retry(delay, signal=signal):
                            return
                        continue
                    yield provider_exception_error_event(
                        provider_name=self._config.provider_name,
                        exc=exc,
                        attempts=attempt + 1,
                        model=model,
                    )
                    return
                except Exception as exc:  # noqa: BLE001 - provider errors are surfaced as events
                    yield provider_exception_error_event(
                        provider_name=self._config.provider_name,
                        exc=exc,
                        attempts=attempt + 1,
                        model=model,
                    )
                    return

        return iterator()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = create_async_client(timeout=self._config.timeout_seconds)
        return self._client

    def _should_retry(
        self,
        attempt: int,
        *,
        status_code: int | None = None,
        body: str = "",
    ) -> bool:
        if attempt >= self._config.max_retries:
            return False
        return status_code is None or _is_retryable_status(status_code, body)


class _ToolCallBuilder:
    def __init__(self, *, call_id: str, item_id: str | None, name: str) -> None:
        self.call_id = call_id
        self.item_id = item_id
        self.name = name
        self.arguments_parts: list[str] = []

    def add_delta(self, delta: str) -> None:
        """Append a streamed tool-argument fragment."""
        self.arguments_parts.append(delta)

    def set_arguments(self, arguments: str) -> None:
        """Replace streamed tool arguments with final provider arguments."""
        self.arguments_parts = [arguments]

    def update_from_item(self, item: Mapping[str, Any]) -> None:
        """Fill in metadata from a completed function-call item."""
        call_id = item.get("call_id")
        if isinstance(call_id, str) and call_id:
            self.call_id = call_id
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            self.item_id = item_id
        name = item.get("name")
        if isinstance(name, str):
            self.name = name

    def build(self) -> ToolCall:
        """Build a complete Tau tool call."""
        arguments_text = "".join(self.arguments_parts)
        arguments = _loads_object(arguments_text) if arguments_text else {}
        if arguments is None:
            arguments = {"_raw_arguments": arguments_text}
        item_id = self.item_id or f"fc_{self.call_id}"
        return ToolCall(
            id=f"{self.call_id}|{item_id}",
            name=self.name,
            arguments=arguments,
        )


def _build_codex_payload(
    *,
    model: str,
    system: str,
    messages: list[AgentMessage],
    tools: list[AgentTool],
    reasoning_effort: str | None = None,
    reasoning_summary: str = "auto",
    supports_images: bool = False,
    prompt_cache_key: str | None = None,
) -> dict[str, JSONValue]:
    payload: dict[str, JSONValue] = {
        "model": model,
        "store": False,
        "stream": True,
        "instructions": system or "You are a helpful assistant.",
        "input": _messages_to_responses_input(messages, supports_images=supports_images),
        "text": {"verbosity": "low"},
        "include": ["reasoning.encrypted_content"],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
    }
    if prompt_cache_key is not None:
        payload["prompt_cache_key"] = prompt_cache_key
    if reasoning_effort is not None:
        payload["reasoning"] = {
            "effort": reasoning_effort,
            "summary": reasoning_summary,
        }
    if tools:
        payload["tools"] = [_tool_to_codex(tool) for tool in tools]
    return payload


def _messages_to_responses_input(
    messages: list[AgentMessage], *, supports_images: bool = False
) -> list[JSONValue]:
    items: list[JSONValue] = []
    assistant_index = 0
    for message in messages:
        if isinstance(message, (UserMessage, CustomMessage)):
            text, images = text_and_images(
                message.content,
                supports_images=supports_images,
                image_placeholder=NON_VISION_USER_IMAGE_PLACEHOLDER,
            )
            content: list[JSONValue] = []
            if text:
                content.append({"type": "input_text", "text": text})
            content.extend(_codex_input_image(image) for image in images)
            items.append({"role": "user", "content": content})
        elif isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ThinkingContent) and block.thinking_signature:
                    try:
                        reasoning_item = loads(block.thinking_signature)
                    except (TypeError, ValueError):
                        reasoning_item = None
                    if isinstance(reasoning_item, dict):
                        items.append(reasoning_item)
                elif isinstance(block, TextContent):
                    items.append(
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": block.text,
                                    "annotations": [],
                                }
                            ],
                            "status": "completed",
                            "id": block.text_signature or f"msg_{assistant_index}",
                        }
                    )
                    assistant_index += 1
            for tool_call in message.tool_calls:
                call_id, item_id = _split_tool_call_id(tool_call.id)
                item: dict[str, JSONValue] = {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": tool_call.name,
                    "arguments": dumps(tool_call.arguments),
                }
                if item_id:
                    item["id"] = item_id
                items.append(item)
        elif isinstance(message, ToolResultMessage):
            call_id, _item_id = _split_tool_call_id(message.tool_call_id)
            text, images = text_and_images(
                message.content,
                supports_images=supports_images,
                image_placeholder=NON_VISION_TOOL_IMAGE_PLACEHOLDER,
            )
            output: JSONValue
            if images:
                output_parts: list[JSONValue] = []
                if text:
                    output_parts.append({"type": "input_text", "text": text})
                output_parts.extend(_codex_input_image(image) for image in images)
                output = output_parts
            else:
                output = text or "(no tool output)"
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
            )
    return items


def _codex_input_image(image: ImageContent) -> dict[str, JSONValue]:
    return {
        "type": "input_image",
        "detail": "auto",
        "image_url": f"data:{image.mime_type};base64,{image.data}",
    }


def _tool_to_codex(tool: AgentTool) -> dict[str, JSONValue]:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": dict(tool.input_schema),
        "strict": None,
    }


async def _codex_provider_events(
    response: httpx.Response,
    *,
    signal: CancellationToken | None,
    provider_name: str = "openai-codex",
) -> AsyncIterator[ProviderEvent]:
    content_parts: list[str] = []
    thinking_parts: list[str] = []
    reasoning_items: dict[str, dict[str, JSONValue]] = {}
    tool_calls: list[ToolCall] = []
    active_tools: list[_ToolCallBuilder] = []
    tools_by_item_id: dict[str, _ToolCallBuilder] = {}
    tools_by_call_id: dict[str, _ToolCallBuilder] = {}
    tools_by_output_index: dict[int, _ToolCallBuilder] = {}
    finish_reason: str | None = None
    usage: Usage | None = None
    terminal_received = False

    async for event in _iter_sse_objects(response):
        if signal is not None and signal.is_cancelled():
            return
        event_type = event.get("type")
        if not isinstance(event_type, str):
            continue

        if event_type in {"error", "response.failed"}:
            code, message = _stream_error_details(event)
            yield provider_stream_error_event(
                provider_name=provider_name,
                code=code,
                message=message,
                event=event,
            )
            return

        if event_type == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, Mapping) and item.get("type") == "reasoning":
                item_id = item.get("id")
                if isinstance(item_id, str):
                    reasoning_items[item_id] = dict(item)
            elif isinstance(item, Mapping) and item.get("type") == "function_call":
                _track_tool_builder(
                    _tool_builder_from_item(item),
                    event,
                    active_tools=active_tools,
                    by_item_id=tools_by_item_id,
                    by_call_id=tools_by_call_id,
                    by_output_index=tools_by_output_index,
                )

        elif event_type == "response.function_call_arguments.delta":
            delta = event.get("delta")
            tool_builder = _tool_builder_for_event(
                event,
                active_tools=active_tools,
                by_item_id=tools_by_item_id,
                by_call_id=tools_by_call_id,
                by_output_index=tools_by_output_index,
            )
            if tool_builder is not None and isinstance(delta, str):
                tool_builder.add_delta(delta)

        elif event_type == "response.function_call_arguments.done":
            arguments = event.get("arguments")
            tool_builder = _tool_builder_for_event(
                event,
                active_tools=active_tools,
                by_item_id=tools_by_item_id,
                by_call_id=tools_by_call_id,
                by_output_index=tools_by_output_index,
            )
            if tool_builder is not None and isinstance(arguments, str):
                tool_builder.set_arguments(arguments)

        elif event_type == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                content_parts.append(delta)
                yield ProviderTextDeltaEvent(delta=delta)

        elif event_type in {
            "response.reasoning.delta",
            "response.reasoning_summary_text.delta",
            "response.reasoning_text.delta",
        }:
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                thinking_parts.append(delta)
                yield ProviderThinkingDeltaEvent(delta=delta)

        elif event_type == "response.reasoning_summary_part.done":
            if thinking_parts:
                separator = "\n\n"
                thinking_parts.append(separator)
                yield ProviderThinkingDeltaEvent(delta=separator)

        elif event_type in {
            "response.output_item.done",
            "response.output_item.completed",
        }:
            item = event.get("item")
            if isinstance(item, Mapping) and item.get("type") == "reasoning":
                item_id = item.get("id")
                if isinstance(item_id, str):
                    reasoning_items[item_id] = dict(item)
            elif isinstance(item, Mapping) and item.get("type") == "function_call":
                tool_builder = _tool_builder_for_event(
                    event,
                    active_tools=active_tools,
                    by_item_id=tools_by_item_id,
                    by_call_id=tools_by_call_id,
                    by_output_index=tools_by_output_index,
                )
                if tool_builder is None:
                    tool_builder = _tool_builder_from_item(item)
                    _track_tool_builder(
                        tool_builder,
                        event,
                        active_tools=active_tools,
                        by_item_id=tools_by_item_id,
                        by_call_id=tools_by_call_id,
                        by_output_index=tools_by_output_index,
                    )
                else:
                    tool_builder.update_from_item(item)
                arguments = item.get("arguments")
                if isinstance(arguments, str):
                    tool_builder.set_arguments(arguments)
                tool_call = tool_builder.build()
                tool_calls.append(tool_call)
                _untrack_tool_builder(
                    tool_builder,
                    active_tools=active_tools,
                    by_item_id=tools_by_item_id,
                    by_call_id=tools_by_call_id,
                    by_output_index=tools_by_output_index,
                )
                yield ProviderToolCallEvent(tool_call=tool_call)
            elif isinstance(item, Mapping) and item.get("type") == "message" and not content_parts:
                text = _text_from_done_message(item)
                if text:
                    content_parts.append(text)
                    yield ProviderTextDeltaEvent(delta=text)

        elif event_type in {
            "response.done",
            "response.completed",
            "response.incomplete",
        }:
            terminal_received = True
            finish_reason = _finish_reason_from_response(event)
            usage = _usage_from_response(event) or usage
            break

    # A clean transport EOF is not a confirmed response completion.
    # Let the canonicalizer report an error with the partial streamed content.
    if not terminal_received:
        return

    content = assistant_content("".join(content_parts), tool_calls)
    if thinking_parts:
        content.insert(
            0,
            ThinkingContent(
                thinking="".join(thinking_parts),
                thinking_signature=(
                    dumps(next(iter(reasoning_items.values()))) if reasoning_items else None
                ),
            ),
        )
    yield ProviderResponseEndEvent(
        message=AssistantMessage(
            content=content,
            usage=usage or Usage(),
        ),
        finish_reason=finish_reason,
    )


async def _iter_sse_objects(response: httpx.Response) -> AsyncIterator[dict[str, JSONValue]]:
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        stripped = line.strip()
        if not stripped:
            if data_lines:
                data = "\n".join(data_lines).strip()
                data_lines = []
                parsed = _loads_object(data)
                if parsed is not None:
                    yield parsed
            continue
        if not stripped.startswith("data:"):
            continue
        value = stripped.removeprefix("data:").strip()
        if value == "[DONE]":
            break
        data_lines.append(value)

    if data_lines:
        parsed = _loads_object("\n".join(data_lines).strip())
        if parsed is not None:
            yield parsed


def _tool_builder_from_item(item: Mapping[str, Any]) -> _ToolCallBuilder:
    call_id = item.get("call_id")
    name = item.get("name")
    item_id = item.get("id")
    return _ToolCallBuilder(
        call_id=call_id if isinstance(call_id, str) and call_id else "call_0",
        item_id=item_id if isinstance(item_id, str) and item_id else None,
        name=name if isinstance(name, str) else "",
    )


def _track_tool_builder(
    builder: _ToolCallBuilder,
    event: Mapping[str, Any],
    *,
    active_tools: list[_ToolCallBuilder],
    by_item_id: dict[str, _ToolCallBuilder],
    by_call_id: dict[str, _ToolCallBuilder],
    by_output_index: dict[int, _ToolCallBuilder],
) -> None:
    if builder not in active_tools:
        active_tools.append(builder)
    if builder.item_id:
        by_item_id[builder.item_id] = builder
    if builder.call_id:
        by_call_id[builder.call_id] = builder
    output_index = _event_output_index(event)
    if output_index is not None:
        by_output_index[output_index] = builder


def _untrack_tool_builder(
    builder: _ToolCallBuilder,
    *,
    active_tools: list[_ToolCallBuilder],
    by_item_id: dict[str, _ToolCallBuilder],
    by_call_id: dict[str, _ToolCallBuilder],
    by_output_index: dict[int, _ToolCallBuilder],
) -> None:
    if builder in active_tools:
        active_tools.remove(builder)
    if builder.item_id and by_item_id.get(builder.item_id) is builder:
        del by_item_id[builder.item_id]
    if builder.call_id and by_call_id.get(builder.call_id) is builder:
        del by_call_id[builder.call_id]
    for output_index, tracked_builder in tuple(by_output_index.items()):
        if tracked_builder is builder:
            del by_output_index[output_index]


def _tool_builder_for_event(
    event: Mapping[str, Any],
    *,
    active_tools: list[_ToolCallBuilder],
    by_item_id: dict[str, _ToolCallBuilder],
    by_call_id: dict[str, _ToolCallBuilder],
    by_output_index: dict[int, _ToolCallBuilder],
) -> _ToolCallBuilder | None:
    item_id = _event_item_id(event)
    if item_id is not None and item_id in by_item_id:
        return by_item_id[item_id]
    call_id = _event_call_id(event)
    if call_id is not None and call_id in by_call_id:
        return by_call_id[call_id]
    output_index = _event_output_index(event)
    if output_index is not None and output_index in by_output_index:
        return by_output_index[output_index]
    if len(active_tools) == 1:
        return active_tools[0]
    return None


def _event_item_id(event: Mapping[str, Any]) -> str | None:
    item_id = event.get("item_id")
    if isinstance(item_id, str) and item_id:
        return item_id
    item = event.get("item")
    if isinstance(item, Mapping):
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            return item_id
    return None


def _event_call_id(event: Mapping[str, Any]) -> str | None:
    call_id = event.get("call_id")
    if isinstance(call_id, str) and call_id:
        return call_id
    item = event.get("item")
    if isinstance(item, Mapping):
        call_id = item.get("call_id")
        if isinstance(call_id, str) and call_id:
            return call_id
    return None


def _event_output_index(event: Mapping[str, Any]) -> int | None:
    output_index = event.get("output_index")
    if isinstance(output_index, int) and not isinstance(output_index, bool):
        return output_index
    return None


def _text_from_done_message(item: Mapping[str, Any]) -> str:
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, Mapping):
            continue
        if part.get("type") == "output_text":
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif part.get("type") == "refusal":
            refusal = part.get("refusal")
            if isinstance(refusal, str):
                parts.append(refusal)
    return "".join(parts)


def _finish_reason_from_response(event: Mapping[str, Any]) -> str | None:
    response = event.get("response")
    if not isinstance(response, Mapping):
        return None
    status = response.get("status")
    if isinstance(status, str):
        return status
    return None


def _int_or_zero(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _usage_from_response(event: Mapping[str, Any]) -> Usage | None:
    """Parse billed usage from a Responses ``response.completed``-style event.

    Cache reads and writes are subtracted from ``input_tokens`` to leave fresh
    input. Cost is left unset (None) because Tau has no per-model pricing table.
    """
    response = event.get("response")
    if not isinstance(response, Mapping):
        return None
    raw = response.get("usage")
    if not isinstance(raw, Mapping):
        return None
    input_details = raw.get("input_tokens_details")
    cache_read = (
        _int_or_zero(input_details.get("cached_tokens"))
        if isinstance(input_details, Mapping)
        else 0
    )
    cache_write = (
        _int_or_zero(input_details.get("cache_write_tokens"))
        if isinstance(input_details, Mapping)
        else 0
    )
    output_details = raw.get("output_tokens_details")
    # Leave reasoning None (not 0) when the provider reports no breakdown,
    # honoring the "None = not reported" contract on Usage.
    reasoning = (
        _int_or_zero(output_details.get("reasoning_tokens"))
        if isinstance(output_details, Mapping)
        else None
    )
    return Usage(
        input=max(0, _int_or_zero(raw.get("input_tokens")) - cache_read - cache_write),
        output=_int_or_zero(raw.get("output_tokens")),
        cache_read=cache_read,
        cache_write=cache_write,
        reasoning=reasoning,
        total_tokens=_int_or_zero(raw.get("total_tokens")),
    )


def _stream_error_details(event: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Extract the machine code and human message from a Codex stream error.

    Codex reports failures either as a top-level ``error`` SSE event with a
    nested ``error`` object (``{"type":"error","error":{"code":...}}``) or
    as ``response.failed`` with the failure under ``response.error``. Looking
    only at top-level fields hides details such as ``server_is_overloaded``
    behind a generic fallback message.
    """
    sources: list[Mapping[str, Any]] = [event]
    nested = event.get("error")
    if isinstance(nested, Mapping):
        sources.append(nested)
    response = event.get("response")
    if isinstance(response, Mapping):
        response_error = response.get("error")
        if isinstance(response_error, Mapping):
            sources.append(response_error)

    message: str | None = None
    code: str | None = None
    for source in sources:
        if message is None:
            raw_message = source.get("message")
            if isinstance(raw_message, str) and raw_message:
                message = raw_message
        if code is None:
            raw_code = source.get("code")
            if isinstance(raw_code, str) and raw_code:
                code = raw_code
    if code is None and isinstance(nested, Mapping):
        nested_type = nested.get("type")
        if isinstance(nested_type, str) and nested_type:
            code = nested_type
    return code, message


_TRANSIENT_STREAM_ERROR_MARKERS = (
    "overloaded",
    "service_unavailable",
    "temporarily_unavailable",
    "rate_limit",
    "internal_error",
    "server_error",
    "timeout",
)


def _stream_error_event_data(event: ProviderErrorEvent) -> dict[str, JSONValue] | None:
    """Return the raw SSE event attached to a provider stream error."""
    data = event.data
    if not isinstance(data, dict):
        return None
    raw = data.get("event")
    return raw if isinstance(raw, dict) else None


def _retryable_stream_error_event(event: ProviderErrorEvent) -> bool:
    """Return True when an in-stream Codex error looks transient and retryable."""
    raw = _stream_error_event_data(event)
    if raw is None:
        return False
    code, message = _stream_error_details(raw)
    haystack = " ".join(part for part in (code, message) if part).lower()
    if not haystack or _is_terminal_rate_limit(haystack):
        return False
    return any(marker in haystack for marker in _TRANSIENT_STREAM_ERROR_MARKERS)


def _build_codex_headers(
    configured_headers: Mapping[str, str] | None,
    *,
    access_token: str,
    account_id: str,
    originator: str,
    session_id: str | None = None,
) -> dict[str, str]:
    headers = {
        **dict(configured_headers or {}),
        "Authorization": f"Bearer {access_token}",
        "chatgpt-account-id": account_id,
        "originator": originator,
        "User-Agent": f"tau ({system()} {release()}; {machine()})",
        "OpenAI-Beta": "responses=experimental",
        "accept": "text/event-stream",
        "content-type": "application/json",
    }
    if session_id is not None:
        headers["session-id"] = session_id
    return headers


def _resolve_codex_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/codex/responses"):
        return normalized
    if normalized.endswith("/codex"):
        return f"{normalized}/responses"
    return f"{normalized}/codex/responses"


def _resolve_codex_models_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/codex/responses"):
        return f"{normalized.removesuffix('/responses')}/models"
    if normalized.endswith("/codex"):
        return f"{normalized}/models"
    return f"{normalized}/codex/models"


def _parse_codex_model_catalog(payload: object) -> RuntimeModelCatalog:
    """Parse models the Codex backend marks visible to ChatGPT accounts."""
    if not isinstance(payload, Mapping):
        return RuntimeModelCatalog(())
    items = payload.get("models")
    if not isinstance(items, list):
        return RuntimeModelCatalog(())

    candidates: list[tuple[int, int, RuntimeModel]] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        model_id = item.get("slug")
        if (
            not isinstance(model_id, str)
            or not model_id
            or model_id in seen
            or item.get("visibility") != "list"
        ):
            continue
        seen.add(model_id)
        limits = _runtime_model_limits(item)
        modalities = _codex_input_modalities(item.get("input_modalities"))
        thinking_levels = _codex_thinking_levels(item.get("supported_reasoning_levels"))
        default_thinking = _codex_thinking_level(item.get("default_reasoning_level"))
        if default_thinking not in thinking_levels:
            default_thinking = None
        priority = item.get("priority")
        candidates.append(
            (
                priority if isinstance(priority, int) and not isinstance(priority, bool) else 0,
                index,
                RuntimeModel(
                    id=model_id,
                    name=(
                        item.get("display_name")
                        if isinstance(item.get("display_name"), str) and item.get("display_name")
                        else None
                    ),
                    limits=limits,
                    input_modalities=modalities,
                    thinking_levels=thinking_levels,
                    default_thinking_level=default_thinking,
                ),
            )
        )
    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    return RuntimeModelCatalog(tuple(candidate[2] for candidate in candidates))


def _codex_input_modalities(value: object) -> tuple[Literal["text", "image"], ...]:
    # Official Codex clients treat an omitted field as legacy text+image support.
    if value is None:
        return ("text", "image")
    if not isinstance(value, list):
        return ("text",)
    known: tuple[Literal["text", "image"], ...] = ("text", "image")
    modalities = tuple(item for item in known if item in value)
    return modalities or ("text",)


def _codex_thinking_levels(value: object) -> tuple[RuntimeThinkingLevel, ...]:
    if not isinstance(value, list):
        return ()
    levels: list[RuntimeThinkingLevel] = []
    for item in value:
        raw = item.get("effort") if isinstance(item, Mapping) else None
        level = _codex_thinking_level(raw)
        if level is not None and level not in levels:
            levels.append(level)
    return tuple(levels)


def _codex_thinking_level(value: object) -> RuntimeThinkingLevel | None:
    if value == "none":
        return "off"
    if value in {"minimal", "low", "medium", "high", "xhigh", "max"}:
        return cast(RuntimeThinkingLevel, value)
    return None


def _parse_codex_model_limits(payload: object) -> dict[str, RuntimeModelLimits]:
    if not isinstance(payload, Mapping):
        return {}
    models = payload.get("models")
    if not isinstance(models, list):
        return {}

    parsed: dict[str, RuntimeModelLimits] = {}
    for item in models:
        if not isinstance(item, Mapping):
            continue
        model = item.get("slug")
        limits = _runtime_model_limits(item)
        if not isinstance(model, str) or not model or limits is None:
            continue
        parsed[model] = limits
    return parsed


def _runtime_model_limits(item: Mapping[object, object]) -> RuntimeModelLimits | None:
    context_window = _positive_int(item.get("context_window")) or _positive_int(
        item.get("max_context_window")
    )
    if context_window is None:
        return None
    effective_percent = _positive_int(item.get("effective_context_window_percent")) or 100
    if effective_percent > 100:
        return None
    return RuntimeModelLimits(
        context_window=context_window,
        max_output_tokens=_positive_int(item.get("max_output_tokens")),
        effective_context_window_percent=effective_percent,
        auto_compact_token_limit=_positive_int(item.get("auto_compact_token_limit")),
    )


def _positive_int(value: object) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def _split_tool_call_id(value: str) -> tuple[str, str | None]:
    if "|" not in value:
        return value, None
    call_id, item_id = value.split("|", 1)
    return call_id, item_id or None


def _loads_object(value: str) -> dict[str, JSONValue] | None:
    try:
        loaded = loads(value)
    except JSONDecodeError:
        return None
    if isinstance(loaded, dict):
        return loaded
    return None


def _is_retryable_status(status_code: int, body: str) -> bool:
    if status_code == 429 and _is_terminal_rate_limit(body):
        return False
    return status_code in {408, 409, 425, 429} or status_code >= 500


def _is_terminal_rate_limit(body: str) -> bool:
    normalized = body.lower()
    markers = (
        "gousagelimiterror",
        "freeusagelimiterror",
        "monthly usage limit reached",
        "available balance",
        "insufficient_quota",
        "out of budget",
        "quota exceeded",
        "billing",
    )
    return any(marker in normalized for marker in markers)
