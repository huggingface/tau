"""Build terminal provider error events that always say what went wrong.

Provider adapters end a failed request with one ``ProviderErrorEvent``. Its
``message`` becomes the assistant message's ``errorMessage`` and its ``data``
becomes the ``provider_error`` diagnostic, so both land in session files,
``agent-calls.jsonl``, RPC events, and the TUI. Some exceptions (httpx
timeouts, ``RemoteProtocolError``) have an empty ``str()``, which used to
leave only a bare "Error". These helpers keep the exception type, HTTP status,
or stream error code in every final error, for every provider.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from tau_agent.messages import AssistantMessage
from tau_agent.types import JSONValue
from tau_ai._provider_events import ProviderErrorEvent
from tau_ai.http_errors import provider_http_error_message

_MAX_CAUSE_DEPTH = 5
_MAX_TEXT_LENGTH = 1000


def describe_exception(exc: BaseException) -> str:
    """Return ``"Type: text"`` for an exception, never an empty string.

    When the exception's own text is empty, the first cause or context with
    text is used instead (httpx wraps httpcore and socket errors that way).
    When nothing in the chain has text, the bare type name is returned.
    """
    name = type(exc).__name__
    text = _exception_text(exc)
    if text:
        return f"{name}: {text}"
    seen: set[int] = {id(exc)}
    current: BaseException | None = exc.__cause__ or exc.__context__
    depth = 0
    while current is not None and id(current) not in seen and depth < _MAX_CAUSE_DEPTH:
        seen.add(id(current))
        cause_text = _exception_text(current)
        if cause_text:
            return f"{name}: {type(current).__name__}: {cause_text}"
        current = current.__cause__ or current.__context__
        depth += 1
    return name


def provider_exception_error_event(
    *,
    provider_name: str,
    exc: BaseException,
    attempts: int,
    model: str | None = None,
    response_provider: str | None = None,
) -> ProviderErrorEvent:
    """Build the final error event for a request that ended in an exception."""
    description = describe_exception(exc)
    data: dict[str, JSONValue] = {
        "attempts": attempts,
        "error_type": type(exc).__name__,
        "error": description,
    }
    status_code = _exception_status_code(exc)
    if status_code is not None:
        data["status_code"] = status_code
    return ProviderErrorEvent(
        message=f"{_request_prefix(provider_name, model, attempts)}: {description}",
        data=data,
        response_provider=response_provider,
    )


def provider_http_error_event(
    *,
    provider_name: str,
    status_code: int,
    body: str,
    attempts: int,
    model: str | None = None,
    response_provider: str | None = None,
) -> ProviderErrorEvent:
    """Build the final error event for an HTTP error response."""
    message = provider_http_error_message(
        provider_name=provider_name,
        status_code=status_code,
        body=body,
        model=model,
    )
    if attempts > 1:
        message = f"{message} (after {attempts} attempts)"
    return ProviderErrorEvent(
        message=message,
        data={
            "status_code": status_code,
            "body": body,
            "attempts": attempts,
            "error_type": "http_status",
        },
        response_provider=response_provider,
    )


def provider_stream_error_message(
    *,
    provider_name: str,
    code: str | None,
    message: str | None,
) -> str:
    """Format an in-stream provider error with both its code and message."""
    code = (code or "").strip()
    message = (message or "").strip()
    if code and message:
        return f"{provider_name} stream error ({code}): {message}"
    if message:
        return f"{provider_name} stream error: {message}"
    if code:
        return f"{provider_name} stream error: {code}"
    return f"{provider_name} stream error with no message"


def provider_stream_error_event(
    *,
    provider_name: str,
    code: str | None,
    message: str | None,
    event: Mapping[str, Any] | None = None,
    attempts: int | None = None,
    response_provider: str | None = None,
) -> ProviderErrorEvent:
    """Build the error event for an error the provider sent inside its stream."""
    data: dict[str, JSONValue] = {"error_type": "stream_error"}
    if code:
        data["error_code"] = code
    if event is not None:
        data["event"] = dict(event)
    if attempts is not None:
        data["attempts"] = attempts
    text = provider_stream_error_message(provider_name=provider_name, code=code, message=message)
    if attempts is not None and attempts > 1:
        text = f"{text} (after {attempts} attempts)"
    return ProviderErrorEvent(message=text, data=data, response_provider=response_provider)


def with_attempts(event: ProviderErrorEvent, attempts: int) -> ProviderErrorEvent:
    """Return a copy of a final error event that records the attempt count."""
    data = dict(event.data or {})
    if "attempts" in data:
        return event
    data["attempts"] = attempts
    message = event.message
    if attempts > 1:
        message = f"{message} (after {attempts} attempts)"
    return event.model_copy(update={"data": data, "message": message})


def provider_error_message_from_details(details: Mapping[str, Any] | None) -> str:
    """Rebuild a readable error message from ``provider_error`` diagnostic details.

    Used when a provider error event or stored message has no text, so callers
    can show the error type, status, or stream code instead of a bare "Error".
    Returns an empty string when the details hold nothing useful.
    """
    if not details:
        return ""
    error = details.get("error")
    error_type = details.get("error_type")
    status_code = details.get("status_code")
    error_code = details.get("error_code")
    parts: list[str] = []
    if isinstance(error, str) and error.strip():
        parts.append(error.strip())
    elif (
        isinstance(error_type, str)
        and error_type
        and error_type
        not in {
            "http_status",
            "stream_error",
        }
    ):
        parts.append(error_type)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        parts.append(f"HTTP {status_code}")
    if isinstance(error_code, str) and error_code:
        parts.append(error_code)
    attempts = details.get("attempts")
    text = ", ".join(parts)
    if text and isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 1:
        text = f"{text} (after {attempts} attempts)"
    return text


def assistant_error_text(message: AssistantMessage, *, fallback: str = "Error") -> str:
    """Return the best available error text for an assistant error message."""
    if message.error_message and message.error_message.strip():
        return message.error_message
    for diagnostic in message.diagnostics or []:
        if diagnostic.type != "provider_error":
            continue
        text = provider_error_message_from_details(diagnostic.details)
        if text:
            return text
    return fallback


def _request_prefix(provider_name: str, model: str | None, attempts: int) -> str:
    prefix = f"{provider_name} request"
    if model:
        prefix = f"{prefix} for model {model}"
    prefix = f"{prefix} failed"
    if attempts > 1:
        prefix = f"{prefix} after {attempts} attempts"
    return prefix


def _exception_text(exc: BaseException) -> str:
    try:
        text = str(exc).strip()
    except Exception:  # noqa: BLE001 - a broken __str__ must not hide the error
        text = ""
    if not text:
        try:
            representation = repr(exc)
        except Exception:  # noqa: BLE001 - a broken __repr__ must not hide the error
            representation = ""
        name = type(exc).__name__
        if representation not in {"", f"{name}()", f"{name}('')", f'{name}("")'}:
            text = representation
    return text[:_MAX_TEXT_LENGTH]


def _exception_status_code(exc: BaseException) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None
