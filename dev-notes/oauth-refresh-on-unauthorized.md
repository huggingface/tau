# OAuth refresh on 401 and the cross-process refresh lock

## What changed

1. **Codex refreshes after a 401.** When an `openai-codex` request (a model
   call or the model-catalog fetch) gets HTTP 401, Tau refreshes the OAuth
   credential and retries the request once with the new access token.
2. **Every OAuth refresh holds a lock shared across processes.** Refreshes take
   an advisory lock on `credentials.json.lock` beside `credentials.json`, in
   addition to the per-process `asyncio.Lock` they already held.
3. **A failed Codex refresh names the fix.** If the refresh token is rejected,
   the error ends with `Run /login openai-codex to sign in again.`

## Why it exists

Tau refreshed the Codex token only once its stored `expires` had passed. OpenAI
sometimes ends a ChatGPT session on its side earlier, for every client at once.
Requests then fail with `401 ... Your authentication token has expired`
(`token_expired`), and Tau kept sending the dead token until the user ran
`/login openai-codex` again. The official Codex app, hit at the same moment,
refreshes right after its 401 and recovers: the refresh token survives these
revocations, only the access token dies.

Refresh tokens rotate. Spending one invalidates it, and OpenAI may treat a
second spend of the same token as replay and cancel the whole login. One Tau
process already serialized its refreshes, but hosts such as tlon run many Tau
processes (one per chat, plus scheduled runs) against one `credentials.json`.
Two of them could read the same credential and spend its refresh token
together. Refreshing on 401 makes that more likely, because a server-side
revocation hits every process at the same moment.

## Architecture

- `tau_ai.openai_codex` stays provider-neutral about storage. `OpenAICodexConfig`
  gains an optional `credential_refresher`, called with the credentials the
  server rejected. It returns credentials to retry with, or `None` when nothing
  can be refreshed (an access token from `OPENAI_CODEX_ACCESS_TOKEN`). The
  stream loop calls it at most once per request; a second 401 surfaces as the
  usual HTTP error, counted as two attempts. The refresh does not spend the
  transient-retry budget.
- `tau_coding.provider_runtime.OpenAICodexCredentialResolver.refresh_rejected`
  is that refresher. Inside the lock it re-reads the store. If the stored access
  token already differs from the rejected one, another task or process (or a
  fresh `/login`) got there first, so it retries with the stored token and
  spends nothing. Otherwise it refreshes and saves the rotated credential.
- `tau_coding.credential_lock.credential_refresh_lock` is the file lock. It
  polls a non-blocking `fcntl.flock` (`msvcrt.locking` on Windows) with
  `asyncio.sleep`, so it never blocks the event loop and a cancelled waiter
  never leaves a held lock behind in a worker thread. The OS drops the lock when
  its holder exits. After 120 s it gives up with `CredentialLockTimeoutError`.
  On a platform with neither API it falls back to the in-process lock alone.
- `_credential_refresh_guard` combines the two locks: the `asyncio.Lock` first,
  so one task per process polls the file, then the file lock. The expiry path,
  the 401 path and `OAuthRuntimeCredentialResolver` (Anthropic, GitHub Copilot
  and extension OAuth providers) all use it. There is one lock per credential
  store rather than per credential, which also serializes the store's
  read-modify-write when two providers refresh at once.

This mirrors Pi's split: the provider adapter only knows "the server rejected
these credentials, give me others"; the coding layer owns the credential file,
its locking, and the `/login` hint.

## Not done

Refresh-on-401 covers only `openai-codex`. Anthropic and OpenAI-compatible
providers resolve auth once outside their retry loops, and the generic
`OAuthProvider.refresh` contract only refreshes expired credentials, so forcing
a refresh would need a protocol change for every OAuth provider. They still get
the cross-process lock.

## How to test

```bash
uv run pytest tests/test_credential_lock.py tests/test_provider_runtime.py
uv run pytest tests/test_tau_ai.py -k "codex and unauthorized"
```

`test_codex_refresh_is_serialized_across_processes` starts three real Python
processes that refresh the same store at once and asserts the refresh token was
spent exactly once. It fails if the file lock is removed.
