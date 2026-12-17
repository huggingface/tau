# Provider error messages

## What changed

Every provider adapter now ends a failed request with an error that says what
went wrong. `tau_ai.provider_errors` builds the final `ProviderErrorEvent` for
all of them:

- `provider_exception_error_event` for transport errors and other exceptions:
  `"<provider> request for model <model> failed after 3 attempts: ReadTimeout"`.
  When `str(exc)` is empty it uses the first cause with text, then the bare type
  name. Data: `attempts`, `error_type`, `error` (and `status_code` for
  `httpx.HTTPStatusError`).
- `provider_http_error_event` for HTTP error responses: status, trimmed provider
  detail, and the attempt count. Data adds `error_type: "http_status"`.
- `provider_stream_error_event` for errors sent inside a 200 stream (Codex and
  Anthropic): `"<provider> stream error (<code>): <message>"`. Data adds
  `error_type: "stream_error"` and `error_code`.

`canonicalize_provider_stream` rebuilds a message from the event data if a
provider still sends an empty one. `assistant_error_text` does the same for
stored messages, so the TUI, the plain transcript, and `agent-calls.jsonl` show
"Error" only when nothing at all is known.

## Why it exists

Several openai-codex requests failed after three attempts with only
`{"message": "Error", "provider": {"attempts": 3}}` in the logs. httpx
timeouts and `RemoteProtocolError` often have an empty `str()`, and the adapters
used `str(exc)` as the whole message, so the cause was lost.

## How it maps to Pi

Pi surfaces provider failures as an assistant message with `stopReason: "error"`
and an `errorMessage`. Tau keeps that shape; it only guarantees the message is
never empty and adds classification fields to the `provider_error` diagnostic.

## How to test

```bash
uv run pytest tests/test_provider_errors.py tests/test_tau_ai.py
```
