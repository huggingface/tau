import webbrowser
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def prevent_browser_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail tests that accidentally launch an external browser."""

    def fail_browser_open(url: str, *_args: object, **_kwargs: object) -> bool:
        pytest.fail(f"Test attempted to open a browser URL: {url}")

    monkeypatch.setattr(webbrowser, "open", fail_browser_open)


@pytest.fixture(autouse=True)
def skip_idle_garbage_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub out the TUI's idle-time GC; it acts on the whole pytest process."""
    monkeypatch.setattr("tau_coding.tui.app._collect_garbage_while_idle", lambda: None)


def isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point home-directory lookups at the pytest temp directory."""
    monkeypatch.delenv("TAU_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Path.home() resolves via USERPROFILE on Windows, so HOME alone does not
    # isolate tests from the developer's real ~/.tau settings.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


@pytest.fixture(autouse=True)
def prevent_user_home_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep every test away from the developer's real home configuration."""
    isolate_home(monkeypatch, tmp_path)


@pytest.fixture(autouse=True)
def exclude_subagents_built_in(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leave the default-on subagents built-in out unless a test opts in.

    It registers tools and prompt guidelines in every session, which would
    change exact tool lists and system prompts asserted across the suite.
    Mark a test with ``@pytest.mark.subagents`` to load it.
    """
    if request.node.get_closest_marker("subagents") is not None:
        return
    import tau_coding.built_in_extensions as declarations

    monkeypatch.setattr(
        declarations,
        "BUILT_IN_EXTENSIONS",
        tuple(item for item in declarations.BUILT_IN_EXTENSIONS if item.name != "subagents"),
    )
