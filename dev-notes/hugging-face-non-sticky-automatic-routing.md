# Hugging Face non-sticky automatic routing

## What changed

Hugging Face sessions still have two routing modes, but automatic mode is now
non-sticky:

- **Automatic:** every request sends the bare model ID, such as
  `moonshotai/Kimi-K3`. Hugging Face chooses the backing provider for that
  request.
- **Fixed:** every request sends the explicit suffix selected by the user or
  configuration, such as `moonshotai/Kimi-K3:deepinfra`.

A successful automatic response may include `x-inference-provider`. Tau records
that value on the assistant message as `responseProvider` and remembers it as
the session's **last observed** provider for diagnostics. It is never copied
into the next request.

## Why

A provider reported by automatic routing describes what handled one response.
It is not a promise that the same provider is a valid explicit route later.
Treating that observation as a pin could make a successful automatic request
turn into a rejected suffixed request on the next turn.

Non-sticky routing keeps the wire request aligned with the user's choice:
automatic means Hugging Face decides every time; fixed means Tau sends exactly
the chosen suffix.

## Resume and compatibility

Session metadata still stores `inference_provider` and
`inference_provider_mode` for API compatibility:

- In `fixed` mode, `inference_provider` is the outbound suffix and survives all
  resume paths.
- In `automatic` mode, `inference_provider` is only the last observed provider.
  Old automatic pins are therefore ignored when constructing the resumed
  runtime, including print, RPC, TUI startup, and in-process session switching.
- A legacy record with a route but no mode remains `fixed`. This conservative
  rule avoids changing a route that may have been explicitly selected by an
  older Tau version.

`/hf route automatic` clears a fixed suffix immediately. Later response headers
update diagnostics only; they do not create a new outbound pin.

## Retry behavior

The OpenAI-compatible provider keeps its existing transient retry rules. An
automatic retry repeats the bare model ID, while a fixed retry repeats the same
explicit suffix. The old coding-session retry that existed only to escape a
sticky automatic pin no longer runs because automatic sessions have no outbound
pin. No other retry classification changed.

## Status and metadata

`/session` distinguishes intent from observation:

```text
Hugging Face inference provider: automatic (last observed openrouter)
Hugging Face inference provider: deepinfra (fixed)
```

Per-response `responseProvider` metadata remains authoritative for diagnostics,
exports, usage reports, and cache analysis.

## Validation

Regression tests cover:

- two automatic calls using the bare model ID after a reported provider;
- print, RPC, TUI, and in-process resume behavior for automatic and fixed modes;
- the legacy missing-mode-as-fixed rule;
- `/hf route automatic` reset and `/session` wording;
- persisted response-provider metadata.

Run the focused checks with:

```bash
uv run pytest tests/test_coding_session.py tests/test_cli.py tests/test_tui_app.py \
  tests/test_session_manager.py tests/test_commands.py tests/test_extensions.py \
  tests/test_provider_runtime.py tests/test_tau_ai.py
uv run ruff check .
uv run ruff format --check .
uv run mypy
```
