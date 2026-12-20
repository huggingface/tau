import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import cast

import pytest

from tau_coding.credential_lock import (
    CredentialLockTimeoutError,
    credential_lock_path,
    credential_refresh_lock,
)
from tau_coding.credentials import FileCredentialStore, OAuthCredential
from tau_coding.oauth_registry import (
    register_oauth_provider,
    reset_oauth_providers,
    unregister_oauth_provider,
)
from tau_coding.oauth_types import OAuthLoginCallbacks, OAuthProvider, OAuthRuntimeAuth
from tau_coding.provider_config import provider_config_from_catalog_entry
from tau_coding.provider_runtime import OAuthRuntimeCredentialResolver


def test_lock_file_sits_beside_the_credential_store(tmp_path: Path) -> None:
    assert credential_lock_path(tmp_path / "credentials.json") == (
        tmp_path / "credentials.json.lock"
    )


@pytest.mark.anyio
async def test_lock_excludes_a_second_holder_until_released(tmp_path: Path) -> None:
    store_path = tmp_path / "home" / "credentials.json"

    async with credential_refresh_lock(store_path):
        assert credential_lock_path(store_path).exists()
        # A second descriptor in the same process conflicts just like another
        # process would, so concurrent holders here exercise the real lock.
        with pytest.raises(CredentialLockTimeoutError):
            async with credential_refresh_lock(store_path, timeout_seconds=0.1):
                pass

    async with credential_refresh_lock(store_path, timeout_seconds=0.1):
        pass


@pytest.mark.anyio
async def test_cancelled_waiter_does_not_keep_the_lock(tmp_path: Path) -> None:
    store_path = tmp_path / "credentials.json"

    async def wait_for_lock() -> None:
        async with credential_refresh_lock(store_path):
            pass

    async with credential_refresh_lock(store_path):
        waiter = asyncio.create_task(wait_for_lock())
        await asyncio.sleep(0.1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    async with credential_refresh_lock(store_path, timeout_seconds=0.5):
        pass


@pytest.mark.anyio
async def test_generic_oauth_resolver_waits_for_the_cross_process_lock(tmp_path: Path) -> None:
    refreshes: list[str] = []

    class FakeOAuthProvider:
        id = "github-copilot"
        name = "Fake"
        flow_kinds = ("device_code",)

        async def login(self, _callbacks: OAuthLoginCallbacks) -> OAuthCredential:
            raise AssertionError("not used")

        async def refresh(self, credential: OAuthCredential) -> OAuthCredential:
            refreshes.append(credential.refresh)
            return OAuthCredential(access="access-2", refresh="refresh-2", expires=9999999999999)

        def runtime_auth(self, credential: OAuthCredential) -> OAuthRuntimeAuth:
            return OAuthRuntimeAuth(api_key=credential.access)

    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "github-copilot",
        OAuthCredential(access="access-1", refresh="refresh-1", expires=1),
    )
    resolver = OAuthRuntimeCredentialResolver(
        provider_config_from_catalog_entry("github-copilot"),
        credential_store=store,
    )
    register_oauth_provider(cast(OAuthProvider, FakeOAuthProvider()))
    try:
        async with credential_refresh_lock(store.path):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(resolver(), timeout=0.2)
        assert refreshes == []
        auth = await resolver()
    finally:
        unregister_oauth_provider("github-copilot")
        reset_oauth_providers()

    assert auth.api_key == "access-2"
    assert refreshes == ["refresh-1"]


_PROCESS_SCRIPT = """
import asyncio
import sys
from pathlib import Path

from tau_ai import OpenAICodexCredentials
from tau_coding import provider_runtime
from tau_coding.credentials import FileCredentialStore, OAuthCredential
from tau_coding.provider_config import OpenAICodexProviderConfig

store_path, log_path, ready_path, go_path, mode = sys.argv[1:6]


async def fake_refresh(refresh_token: str) -> OAuthCredential:
    # Record every spend of a refresh token, then hold the refresh open long
    # enough that an unserialized second process would spend it too.
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(refresh_token + "\\n")
    await asyncio.sleep(0.5)
    return OAuthCredential(
        access="access-2",
        refresh="refresh-2",
        expires=9999999999999,
        account_id="account-1",
    )


provider_runtime.refresh_openai_codex_token = fake_refresh


async def main() -> None:
    resolver = provider_runtime.OpenAICodexCredentialResolver(
        OpenAICodexProviderConfig(),
        credential_store=FileCredentialStore(Path(store_path)),
    )
    Path(ready_path).touch()
    while not Path(go_path).exists():
        await asyncio.sleep(0.005)
    if mode == "unauthorized":
        credentials = await resolver.refresh_rejected(
            OpenAICodexCredentials(access_token="access-1", account_id="account-1")
        )
    else:
        credentials = await resolver()
    assert credentials is not None
    print(credentials.access_token)


asyncio.run(main())
"""


@pytest.mark.parametrize("mode", ["expired", "unauthorized"])
def test_codex_refresh_is_serialized_across_processes(tmp_path: Path, mode: str) -> None:
    """Processes sharing one credentials.json must spend a refresh token once."""
    store = FileCredentialStore(tmp_path / "credentials.json")
    store.set_oauth(
        "openai-codex",
        OAuthCredential(
            access="access-1",
            refresh="refresh-1",
            expires=1 if mode == "expired" else 9999999999999,
            account_id="account-1",
        ),
    )
    script = tmp_path / "refresh_process.py"
    script.write_text(_PROCESS_SCRIPT, encoding="utf-8")
    log_path = tmp_path / "refreshes.log"
    go_path = tmp_path / "go"
    ready_paths = [tmp_path / f"ready-{index}" for index in range(3)]
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                str(script),
                str(store.path),
                str(log_path),
                str(ready_path),
                str(go_path),
                mode,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )
        for ready_path in ready_paths
    ]
    try:
        deadline = time.monotonic() + 60
        while not all(path.exists() for path in ready_paths):
            if any(process.poll() is not None for process in processes):
                break
            assert time.monotonic() < deadline, "refresh processes did not start"
            time.sleep(0.01)
        go_path.touch()
        results = [process.communicate(timeout=60) for process in processes]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()

    for process, (_stdout, stderr) in zip(processes, results, strict=True):
        assert process.returncode == 0, stderr
    assert [stdout.strip() for stdout, _stderr in results] == ["access-2"] * 3
    assert log_path.read_text(encoding="utf-8").splitlines() == ["refresh-1"]
    saved = store.get_oauth("openai-codex")
    assert saved is not None
    assert saved.refresh == "refresh-2"
