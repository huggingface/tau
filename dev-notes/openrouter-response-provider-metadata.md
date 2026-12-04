# OpenRouter response-provider metadata

Tau's built-in `openrouter` provider can route each chat completion to a different
backend. Tau now opts streaming `/chat/completions` requests into OpenRouter's
routing metadata with `X-OpenRouter-Metadata: enabled`.

The OpenAI-compatible stream parser reads
`openrouter_metadata.endpoints.available` from every chunk, including chunks
without choices or text. It saves a provider only when exactly one distinct,
nonempty `provider` has `selected: true`. Unselected candidates, failed-attempt
metadata, malformed values, missing metadata, and conflicting selected providers
do not produce a value.

The selected backend is stored on the final `AssistantMessage` as
`response_provider`; the logical `provider` remains `openrouter`. Existing event
and session persistence carries both values into JSONL and the HTML export Usage
table. Missing or ambiguous backend metadata renders as `-`.

This behavior is scoped to the built-in logical OpenRouter provider's streaming
chat calls. It does not change routing, pin a backend, perform another lookup, or
backfill existing sessions. OpenAI-compatible integrations with other provider
names neither request nor parse this metadata.

## Validation

Mocked SSE tests cover metadata-only chunks, explicit selection, candidate and
failed-attempt rejection, missing/blank/conflicting metadata, and non-OpenRouter
isolation. An export regression verifies the logical and response providers stay
in separate Usage columns.

```bash
uv run pytest tests/test_tau_ai.py tests/test_session_export.py
uv run ruff check .
uv run ruff format --check .
uv run mypy
```
