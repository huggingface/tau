import asyncio
from dataclasses import replace

import httpx
import pytest

from tau_agent import UserMessage
from tau_ai import (
    AnthropicProvider,
    AssistantErrorEvent,
    OpenAICodexConfig,
    OpenAICodexCredentials,
    OpenAICodexProvider,
    OpenAICompatibleProvider,
)
from tau_coding import provider_runtime
from tau_coding.credential_lock import credential_refresh_lock
from tau_coding.credentials import FileCredentialStore, OAuthCredential
from tau_coding.oauth import OAuthError
from tau_coding.provider_config import (
    AnthropicProviderConfig,
    OpenAICodexProviderConfig,
    OpenAICompatibleProviderConfig,
    ProviderConfigError,
    ProviderModelMetadata,
    provider_config_from_catalog_entry,
    resolve_startup_thinking_level,
)
from tau_coding.provider_runtime import (
    OpenAICodexCredentialResolver,
    create_model_provider,
    outbound_huggingface_inference_provider,
)


def test_create_model_provider_returns_openai_codex_provider(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")

    provider = create_model_provider(
        OpenAICodexProviderConfig(),
        credential_store=store,
    )

    assert isinstance(provider, OpenAICodexProvider)
    assert provider._config.client_version_resolver is not None


def test_create_model_provider_uses_codex_model_image_capability(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    config = provider_config_from_catalog_entry("openai-codex")

    vision_provider = create_model_provider(
        config,
        credential_store=store,
        model="gpt-5.6-sol",
    )
    text_provider = create_model_provider(
        config,
        credential_store=store,
        model="gpt-5.3-codex-spark",
    )

    assert isinstance(vision_provider, OpenAICodexProvider)
    assert isinstance(text_provider, OpenAICodexProvider)
    assert vision_provider._config.supports_images is True
    assert text_provider._config.supports_images is False


def test_direct_openai_runtime_enables_responses_cache_affinity(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("openai", "sk-test")

    provider = create_model_provider(
        provider_config_from_catalog_entry("openai"),
        credential_store=store,
        model="gpt-5.4",
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider._config.compat["supportsPromptCacheKey"] is True
    assert provider._config.compat["sendSessionAffinityHeaders"] is True
    assert provider._config.compat["sessionAffinityFormat"] == "openai"


def test_automatic_huggingface_observation_is_not_an_outbound_route() -> None:
    assert outbound_huggingface_inference_provider("openrouter", "automatic") is None
    assert outbound_huggingface_inference_provider("deepinfra", "fixed") == "deepinfra"


def test_huggingface_runtime_pins_backing_provider_with_model_alias(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("huggingface", "hf-test")
    config = provider_config_from_catalog_entry("huggingface")

    provider = create_model_provider(
        config,
        credential_store=store,
        model="zai-org/GLM-5.2",
        inference_provider="deepinfra",
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider._config.model_aliases == {"zai-org/GLM-5.2": "zai-org/GLM-5.2:deepinfra"}


def test_huggingface_runtime_rejects_policy_suffix(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("huggingface", "hf-test")

    with pytest.raises(ProviderConfigError, match="explicit"):
        create_model_provider(
            provider_config_from_catalog_entry("huggingface"),
            credential_store=store,
            model="zai-org/GLM-5.2",
            inference_provider="fastest",
        )


def test_compatible_gateway_defaults_to_no_openai_cache_affinity(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("together", "gateway-key")

    provider = create_model_provider(
        provider_config_from_catalog_entry("together"),
        credential_store=store,
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider._config.compat["supportsPromptCacheKey"] is False
    assert provider._config.compat["sendSessionAffinityHeaders"] is False


def test_create_model_provider_uses_anthropic_oauth_runtime_auth(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "anthropic",
        OAuthCredential(
            access="anthropic-oauth-access",
            refresh="anthropic-refresh",
            expires=9999999999999,
        ),
    )

    provider = create_model_provider(AnthropicProviderConfig(), credential_store=store)

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.bearer_auth is True
    assert provider._config.credential_resolver is not None
    assert provider._config.oauth_system_prompt is not None
    assert provider._config.headers is not None
    assert provider._config.headers["Authorization"] == "Bearer anthropic-oauth-access"
    # Subscription auth is not billed per token, so ask for the 1 hour cache TTL.
    assert provider._config.cache_retention == "long"


def test_anthropic_api_key_auth_keeps_the_default_cache_retention(tmp_path) -> None:
    """1h cache writes cost 2x base, so an API-key user must not get them silently."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("anthropic", "sk-test")

    provider = create_model_provider(AnthropicProviderConfig(), credential_store=store)

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "short"


@pytest.mark.parametrize(
    "provider_name",
    ["minimax", "minimax-cn", "fireworks", "vercel-ai-gateway"],
)
def test_anthropic_protocol_gateways_disable_cache_breakpoints(
    provider_name: str,
    tmp_path,
) -> None:
    """Gateways speaking the Anthropic protocol may reject cache_control blocks."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key(provider_name, "gateway-key")
    config = provider_config_from_catalog_entry(provider_name)

    provider = create_model_provider(config, credential_store=store)

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "none"


def test_provider_compat_can_re_enable_cache_breakpoints_on_a_gateway(tmp_path) -> None:
    """A gateway proxying real Claude must be able to opt back in without a source edit."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("minimax", "gateway-key")
    config = provider_config_from_catalog_entry("minimax")
    config = replace(config, compat={**config.compat, "supportsCacheControl": True})

    provider = create_model_provider(config, credential_store=store)

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "short"
    assert provider._config.cache_control_on_tools is True


def test_provider_compat_can_clamp_the_one_hour_ttl_on_oauth(tmp_path) -> None:
    """The escape hatch if Anthropic ever stops honoring ttl=1h on subscriptions."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "anthropic",
        OAuthCredential(access="a", refresh="r", expires=9999999999999),
    )
    config = replace(AnthropicProviderConfig(), compat={"supportsLongCacheRetention": False})

    provider = create_model_provider(config, credential_store=store)

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "short"


def test_provider_compat_can_suppress_only_the_tools_breakpoint(tmp_path) -> None:
    """Some gateways accept cache_control everywhere except inside tool objects."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_api_key("anthropic", "sk-test")
    config = replace(AnthropicProviderConfig(), compat={"supportsCacheControlOnTools": False})

    provider = create_model_provider(config, credential_store=store)

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "short"
    assert provider._config.cache_control_on_tools is False


def test_copilot_anthropic_protocol_models_disable_cache_breakpoints(tmp_path) -> None:
    """Copilot proxies the Anthropic protocol, so it gets no cache_control either."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "github-copilot",
        OAuthCredential(
            access="tid=1;proxy-ep=proxy.business.githubcopilot.com",
            refresh="github-token",
            expires=9999999999999,
        ),
    )

    provider = create_model_provider(
        provider_config_from_catalog_entry("github-copilot"),
        credential_store=store,
        model="claude-haiku-4.5",
    )

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "none"


def test_copilot_model_metadata_compat_can_enable_cache_breakpoints(tmp_path) -> None:
    """Per-model compat reaches the openai-compatible Anthropic-protocol branch."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "github-copilot",
        OAuthCredential(
            access="tid=1;proxy-ep=proxy.business.githubcopilot.com",
            refresh="github-token",
            expires=9999999999999,
        ),
    )
    config = provider_config_from_catalog_entry("github-copilot")
    metadata = config.model_metadata["claude-haiku-4.5"]
    config = replace(
        config,
        model_metadata={
            **config.model_metadata,
            "claude-haiku-4.5": replace(
                metadata, compat={**metadata.compat, "supportsCacheControl": True}
            ),
        },
    )

    provider = create_model_provider(config, credential_store=store, model="claude-haiku-4.5")

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.cache_retention == "long"


def test_create_model_provider_uses_model_max_tokens_for_anthropic_protocol_model(
    tmp_path,
) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "github-copilot",
        OAuthCredential(
            access="tid=1",
            refresh="github-token",
            expires=9999999999999,
        ),
    )
    catalog_config = provider_config_from_catalog_entry("github-copilot")
    assert isinstance(catalog_config, OpenAICompatibleProviderConfig)
    metadata = dict(catalog_config.model_metadata)
    metadata["claude-haiku-4.5"] = replace(metadata["claude-haiku-4.5"], max_tokens=64_000)
    provider_config = replace(catalog_config, model_metadata=metadata)

    provider = create_model_provider(
        provider_config,
        credential_store=store,
        model="claude-haiku-4.5",
    )

    assert isinstance(provider, AnthropicProvider)
    assert provider._config.max_tokens == 64_000


def test_create_model_provider_uses_copilot_token_base_url(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "github-copilot",
        OAuthCredential(
            access="tid=1;proxy-ep=proxy.business.githubcopilot.com",
            refresh="github-token",
            expires=9999999999999,
        ),
    )
    provider = create_model_provider(
        provider_config_from_catalog_entry("github-copilot"),
        credential_store=store,
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider._config.base_url == "https://api.business.githubcopilot.com"
    assert provider._config.credential_resolver is not None


def test_create_model_provider_rejects_model_not_declared_for_provider(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    provider_config = OpenAICompatibleProviderConfig(
        name="local",
        models=("qwen",),
        default_model="qwen",
    )

    with pytest.raises(
        ProviderConfigError,
        match="Model is not configured for provider local: llama",
    ):
        create_model_provider(provider_config, credential_store=store, model="llama")


def test_create_model_provider_maps_codex_reasoning_effort_like_pi(tmp_path) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    provider_config = OpenAICodexProviderConfig(
        thinking_levels=("off", "minimal", "low", "medium", "high", "xhigh"),
        thinking_models=("gpt-5.5",),
        thinking_parameter="reasoning.effort",
    )

    off_provider = create_model_provider(
        provider_config,
        credential_store=store,
        model="gpt-5.5",
        thinking_level="off",
    )
    minimal_provider = create_model_provider(
        provider_config,
        credential_store=store,
        model="gpt-5.5",
        thinking_level="minimal",
    )
    xhigh_provider = create_model_provider(
        provider_config,
        credential_store=store,
        model="gpt-5.5",
        thinking_level="xhigh",
    )

    assert isinstance(off_provider, OpenAICodexProvider)
    assert isinstance(minimal_provider, OpenAICodexProvider)
    assert isinstance(xhigh_provider, OpenAICodexProvider)
    assert off_provider._config.reasoning_effort is None
    assert minimal_provider._config.reasoning_effort == "low"
    assert xhigh_provider._config.reasoning_effort == "xhigh"


def test_create_model_provider_coerces_unsupported_startup_thinking_level(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    # Regression: startup used to pass the global default ("medium") straight
    # to create_model_provider, which crashed for models like kimi-code:k3
    # that only support xhigh. Now k3 also supports low and high.
    monkeypatch.setenv("TAU_TEST_KIMI_CODE_API_KEY", "test-key")
    store = FileCredentialStore(tmp_path / "credentials.json")
    provider_config = OpenAICompatibleProviderConfig(
        name="kimi-code",
        api_key_env="TAU_TEST_KIMI_CODE_API_KEY",
        models=("k3",),
        default_model="k3",
        thinking_levels=("low", "medium", "high", "xhigh"),
        thinking_default="xhigh",
        thinking_parameter="reasoning_effort",
        model_metadata={
            "k3": ProviderModelMetadata(
                reasoning=True,
                thinking_level_map={
                    "off": None,
                    "minimal": None,
                    "low": "low",
                    "medium": None,
                    "high": "high",
                    "xhigh": "max",
                },
            ),
        },
    )

    with pytest.raises(
        ProviderConfigError,
        match="Thinking mode medium is not available for kimi-code:k3",
    ):
        create_model_provider(
            provider_config,
            credential_store=store,
            model="k3",
            thinking_level="medium",
        )

    provider = create_model_provider(
        provider_config,
        credential_store=store,
        model="k3",
        thinking_level=resolve_startup_thinking_level(provider_config, "k3"),
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider._config.reasoning_effort == "max"


@pytest.mark.anyio
async def test_openai_codex_credential_resolver_refreshes_expired_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "openai-codex",
        OAuthCredential(
            access="old-access",
            refresh="old-refresh",
            expires=1,
            account_id="old-account",
        ),
    )

    async def fake_refresh(refresh_token: str) -> OAuthCredential:
        assert refresh_token == "old-refresh"
        return OAuthCredential(
            access="new-access",
            refresh="new-refresh",
            expires=9999999999999,
            account_id="new-account",
        )

    monkeypatch.setattr(provider_runtime, "refresh_openai_codex_token", fake_refresh)

    resolver = OpenAICodexCredentialResolver(
        OpenAICodexProviderConfig(),
        credential_store=store,
    )

    credentials = await resolver()

    assert credentials.access_token == "new-access"
    assert credentials.account_id == "new-account"
    assert store.get_oauth("openai-codex") == OAuthCredential(
        access="new-access",
        refresh="new-refresh",
        expires=9999999999999,
        account_id="new-account",
    )


_FRESH_EXPIRY = 9999999999999
_CODEX_TEXT_SSE = (
    'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
    'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
)


def _codex_store(tmp_path, *, access: str = "access-1", expires: int = _FRESH_EXPIRY):
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "openai-codex",
        OAuthCredential(
            access=access,
            refresh=access.replace("access", "refresh"),
            expires=expires,
            account_id="account-1",
        ),
    )
    return store


def _rotating_refresh(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fake OpenAI's token endpoint: rotate tokens and reject a spent refresh token."""
    spent: list[str] = []

    async def fake_refresh(refresh_token: str) -> OAuthCredential:
        if refresh_token in spent:
            raise OAuthError("OpenAI Codex token refresh failed (400): refresh_token_reused")
        spent.append(refresh_token)
        await asyncio.sleep(0.01)  # let racing tasks reach the same refresh
        generation = len(spent) + 1
        return OAuthCredential(
            access=f"access-{generation}",
            refresh=f"refresh-{generation}",
            expires=_FRESH_EXPIRY,
            account_id="account-1",
        )

    monkeypatch.setattr(provider_runtime, "refresh_openai_codex_token", fake_refresh)
    return spent


def test_create_model_provider_wires_codex_refresh_on_unauthorized(tmp_path) -> None:
    provider = create_model_provider(
        OpenAICodexProviderConfig(),
        credential_store=FileCredentialStore(tmp_path / "credentials.json"),
    )

    assert isinstance(provider, OpenAICodexProvider)
    resolver = provider._config.credential_resolver
    assert isinstance(resolver, OpenAICodexCredentialResolver)
    assert provider._config.credential_refresher == resolver.refresh_rejected


@pytest.mark.anyio
async def test_codex_unauthorized_refreshes_once_retries_and_saves(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _codex_store(tmp_path)
    spent = _rotating_refresh(monkeypatch)
    resolver = OpenAICodexCredentialResolver(OpenAICodexProviderConfig(), credential_store=store)
    tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        tokens.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer access-1":
            return httpx.Response(
                401,
                json={"error": {"message": "Your authentication token has expired."}},
            )
        return httpx.Response(
            200, text=_CODEX_TEXT_SSE, headers={"content-type": "text/event-stream"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICodexProvider(
            OpenAICodexConfig(
                credential_resolver=resolver,
                credential_refresher=resolver.refresh_rejected,
                base_url="https://chatgpt.test/backend-api",
                max_retries=0,
            ),
            client=client,
        )
        events = [
            event
            async for event in provider.stream_response(
                model="gpt-5.5",
                system="You are Tau.",
                messages=[UserMessage(content="Say ok")],
                tools=[],
            )
        ]

    assert events[-1].type == "done"
    assert spent == ["refresh-1"]
    assert tokens == ["Bearer access-1", "Bearer access-2"]
    assert store.get_oauth("openai-codex") == OAuthCredential(
        access="access-2",
        refresh="refresh-2",
        expires=_FRESH_EXPIRY,
        account_id="account-1",
    )


@pytest.mark.anyio
async def test_codex_unauthorized_after_refresh_surfaces_without_looping(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _codex_store(tmp_path)
    spent = _rotating_refresh(monkeypatch)
    resolver = OpenAICodexCredentialResolver(OpenAICodexProviderConfig(), credential_store=store)
    requests = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(401, json={"error": {"code": "token_expired"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICodexProvider(
            OpenAICodexConfig(
                credential_resolver=resolver,
                credential_refresher=resolver.refresh_rejected,
                base_url="https://chatgpt.test/backend-api",
                provider_name="openai-codex",
                max_retries=3,
            ),
            client=client,
        )
        events = [
            event
            async for event in provider.stream_response(
                model="gpt-5.5",
                system="You are Tau.",
                messages=[UserMessage(content="Say ok")],
                tools=[],
            )
        ]

    assert requests == 2
    assert spent == ["refresh-1"]
    assert isinstance(events[-1], AssistantErrorEvent)
    assert events[-1].error.error_message == (
        "openai-codex request failed with status 401 for model gpt-5.5: "
        "token_expired (after 2 attempts)"
    )


@pytest.mark.anyio
async def test_codex_refresh_rejected_uses_newer_stored_token_without_refreshing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    # Another task or process already rotated the token after our request left.
    store = _codex_store(tmp_path, access="access-2")
    spent = _rotating_refresh(monkeypatch)
    resolver = OpenAICodexCredentialResolver(OpenAICodexProviderConfig(), credential_store=store)

    credentials = await resolver.refresh_rejected(
        OpenAICodexCredentials(access_token="access-1", account_id="account-1")
    )

    assert credentials == OpenAICodexCredentials(access_token="access-2", account_id="account-1")
    assert spent == []


@pytest.mark.anyio
async def test_codex_concurrent_unauthorized_resolvers_refresh_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _codex_store(tmp_path)
    spent = _rotating_refresh(monkeypatch)
    rejected = OpenAICodexCredentials(access_token="access-1", account_id="account-1")
    resolvers = [
        OpenAICodexCredentialResolver(
            OpenAICodexProviderConfig(),
            credential_store=FileCredentialStore(store.path),
        )
        for _ in range(3)
    ]

    results = await asyncio.gather(*(resolver.refresh_rejected(rejected) for resolver in resolvers))

    assert spent == ["refresh-1"]
    assert {credentials.access_token for credentials in results if credentials} == {"access-2"}
    saved = store.get_oauth("openai-codex")
    assert saved is not None
    assert saved.refresh == "refresh-2"


@pytest.mark.anyio
async def test_codex_failed_refresh_after_unauthorized_names_login_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _codex_store(tmp_path)

    async def revoked(_refresh_token: str) -> OAuthCredential:
        raise OAuthError("OpenAI Codex token refresh failed (401): refresh_token_invalidated")

    monkeypatch.setattr(provider_runtime, "refresh_openai_codex_token", revoked)
    resolver = OpenAICodexCredentialResolver(OpenAICodexProviderConfig(), credential_store=store)
    requests = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(401, json={"error": {"code": "token_expired"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICodexProvider(
            OpenAICodexConfig(
                credential_resolver=resolver,
                credential_refresher=resolver.refresh_rejected,
                base_url="https://chatgpt.test/backend-api",
                provider_name="openai-codex",
                max_retries=3,
            ),
            client=client,
        )
        events = [
            event
            async for event in provider.stream_response(
                model="gpt-5.5",
                system="You are Tau.",
                messages=[UserMessage(content="Say ok")],
                tools=[],
            )
        ]

    assert requests == 1
    assert isinstance(events[-1], AssistantErrorEvent)
    assert "refresh_token_invalidated" in events[-1].error.error_message
    assert "Run /login openai-codex to sign in again." in events[-1].error.error_message
    # The dead credential stays for /login to replace; nothing is deleted.
    saved = store.get_oauth("openai-codex")
    assert saved is not None
    assert saved.access == "access-1"


@pytest.mark.anyio
async def test_codex_failed_expiry_refresh_names_login_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    store = _codex_store(tmp_path, expires=1)

    async def revoked(_refresh_token: str) -> OAuthCredential:
        raise OAuthError("OpenAI Codex token refresh failed (400): refresh_token_reused")

    monkeypatch.setattr(provider_runtime, "refresh_openai_codex_token", revoked)
    resolver = OpenAICodexCredentialResolver(OpenAICodexProviderConfig(), credential_store=store)

    with pytest.raises(OAuthError, match=r"Run /login openai-codex to sign in again\."):
        await resolver()


@pytest.mark.anyio
async def test_codex_refresh_rejected_cannot_refresh_an_environment_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    spent = _rotating_refresh(monkeypatch)
    resolver = OpenAICodexCredentialResolver(
        OpenAICodexProviderConfig(),
        credential_store=FileCredentialStore(tmp_path / "credentials.json"),
    )

    credentials = await resolver.refresh_rejected(
        OpenAICodexCredentials(access_token="env-token", account_id="account-1")
    )

    assert credentials is None
    assert spent == []


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["expired", "unauthorized"])
async def test_codex_refresh_waits_for_the_cross_process_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    path: str,
) -> None:
    store = _codex_store(tmp_path, expires=1 if path == "expired" else _FRESH_EXPIRY)
    spent = _rotating_refresh(monkeypatch)
    resolver = OpenAICodexCredentialResolver(OpenAICodexProviderConfig(), credential_store=store)

    async def resolve() -> OpenAICodexCredentials | None:
        if path == "expired":
            return await resolver()
        return await resolver.refresh_rejected(
            OpenAICodexCredentials(access_token="access-1", account_id="account-1")
        )

    # Another process holds the lock: the refresh must wait for it.
    async with credential_refresh_lock(store.path):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(resolve(), timeout=0.2)
    assert spent == []

    credentials = await resolve()

    assert credentials is not None
    assert credentials.access_token == "access-2"
    assert spent == ["refresh-1"]
