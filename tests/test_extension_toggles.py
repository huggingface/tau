"""Turning extensions on and off: settings.json, the flag, /extensions and RPC."""

import json
from io import StringIO
from pathlib import Path

import pytest

from tau_agent.session import JsonlSessionStorage
from tau_ai import FakeProvider
from tau_coding import CodingSession, CodingSessionConfig, TauPaths
from tau_coding.built_in_extensions import BuiltInExtension
from tau_coding.extensions import ExtensionAPI, ExtensionRuntime
from tau_coding.extensions.loader import ExtensionStatus
from tau_coding.extensions.settings import (
    DISABLED_ENV,
    ENABLED_ENV,
    ExtensionSettingsError,
    disabled_extensions,
    disabled_from_environment,
    load_disabled_extensions,
    save_disabled_extensions,
)
from tau_coding.resources import TauResourcePaths
from tau_coding.rpc import RpcServer
from tau_coding.tui.app import ExtensionsPickerScreen

pytestmark = pytest.mark.anyio

USER_EXTENSION = """
from pathlib import Path


def setup(tau):
    Path(__file__).with_suffix(".ran").write_text("yes")
    tau.add_prompt_guideline("user extension ran")
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _no_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DISABLED_ENV, raising=False)
    monkeypatch.delenv(ENABLED_ENV, raising=False)


def _paths(tmp_path: Path) -> TauResourcePaths:
    return TauResourcePaths(
        root=tmp_path / "home-tau",
        cwd=tmp_path / "project",
        agents_root=tmp_path / "home-agents",
    )


def _tau_paths(tmp_path: Path) -> TauPaths:
    return TauPaths(home=tmp_path / "home-tau", agents_home=tmp_path / "home-agents")


def _write_user_extension(tmp_path: Path, name: str = "greeter") -> Path:
    directory = tmp_path / "home-tau" / "extensions"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.py"
    path.write_text(USER_EXTENSION, encoding="utf-8")
    return path


def _built_in(name: str, calls: list[str]) -> BuiltInExtension:
    def setup(tau: ExtensionAPI) -> None:
        calls.append(name)
        tau.add_prompt_guideline(f"{name} ran")

    return BuiltInExtension(name=name, setup=setup)


def _config(tmp_path: Path) -> CodingSessionConfig:
    paths = _paths(tmp_path)
    assert paths.cwd is not None
    paths.cwd.mkdir(parents=True, exist_ok=True)
    return CodingSessionConfig(
        provider=FakeProvider([]),
        model="fake",
        storage=JsonlSessionStorage(tmp_path / "session.jsonl"),
        cwd=paths.cwd,
        resource_paths=paths,
    )


# -- settings.json ------------------------------------------------------------


def test_saving_keeps_other_settings_and_drops_an_empty_list(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    paths.home.mkdir(parents=True)
    settings = paths.home / "settings.json"
    settings.write_text(json.dumps({"shellCommandPrefix": "source ~/.zshrc"}))

    save_disabled_extensions(paths, ["subagents", " ", "llama.cpp", "subagents"])

    assert json.loads(settings.read_text()) == {
        "shellCommandPrefix": "source ~/.zshrc",
        "extensions": {"disabled": ["llama.cpp", "subagents"]},
    }
    assert load_disabled_extensions(paths) == {"llama.cpp", "subagents"}

    save_disabled_extensions(paths, [])

    assert json.loads(settings.read_text()) == {"shellCommandPrefix": "source ~/.zshrc"}


def test_saving_writes_through_a_symlinked_settings_file(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    paths.home.mkdir(parents=True)
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}")
    (paths.home / "settings.json").symlink_to(real)

    save_disabled_extensions(paths, ["subagents"])

    assert (paths.home / "settings.json").is_symlink()
    assert json.loads(real.read_text()) == {"extensions": {"disabled": ["subagents"]}}


def test_a_broken_settings_file_is_reported_and_left_alone(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    paths.home.mkdir(parents=True)
    settings = paths.home / "settings.json"
    settings.write_text("{not json")

    with pytest.raises(ExtensionSettingsError):
        load_disabled_extensions(paths)
    with pytest.raises(ExtensionSettingsError):
        save_disabled_extensions(paths, ["subagents"])
    assert settings.read_text() == "{not json"

    settings.write_text(json.dumps({"extensions": {"disabled": "subagents"}}))
    with pytest.raises(ExtensionSettingsError):
        load_disabled_extensions(paths)


def test_the_flag_adds_to_the_settings_file(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    save_disabled_extensions(paths, ["subagents"])

    assert disabled_from_environment({DISABLED_ENV: " llama.cpp, ,x "}) == {"llama.cpp", "x"}
    assert disabled_extensions(paths, {DISABLED_ENV: "llama.cpp"}) == (
        {"subagents", "llama.cpp"},
        None,
    )


def test_an_unreadable_list_counts_as_empty_at_startup_with_a_warning(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    paths.home.mkdir(parents=True)
    (paths.home / "settings.json").write_text(json.dumps({"extensions": []}))

    names, problem = disabled_extensions(paths, {DISABLED_ENV: "x"})

    assert names == {"x"}
    assert problem is not None and "must be a JSON object" in problem


def test_a_failed_write_is_a_settings_error(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    paths.home.mkdir(parents=True)
    paths.home.chmod(0o500)
    try:
        with pytest.raises(ExtensionSettingsError, match="Could not write"):
            save_disabled_extensions(paths, ["subagents"])
    finally:
        paths.home.chmod(0o700)


# -- loading ------------------------------------------------------------------


def test_a_disabled_user_extension_is_never_imported(tmp_path: Path) -> None:
    path = _write_user_extension(tmp_path)
    runtime = ExtensionRuntime(built_in_extensions=(), disabled_extensions={"greeter"})

    runtime.load(_paths(tmp_path))

    assert not path.with_suffix(".ran").exists()
    assert runtime.extension_names == ()
    assert runtime.extension_statuses == (ExtensionStatus("greeter", "user", path, "off"),)


def test_an_explicit_path_loads_even_when_its_name_is_disabled(tmp_path: Path) -> None:
    path = _write_user_extension(tmp_path / "elsewhere")
    runtime = ExtensionRuntime(built_in_extensions=(), disabled_extensions={"greeter"})

    runtime.load(_paths(tmp_path), extra_paths=(path,))

    assert path.with_suffix(".ran").exists()
    assert runtime.extension_statuses[0].state == "on"
    assert runtime.extension_statuses[0].source == "explicit"


def test_an_explicit_path_loads_even_when_a_disabled_user_copy_has_its_name(
    tmp_path: Path,
) -> None:
    user_copy = _write_user_extension(tmp_path)
    explicit = _write_user_extension(tmp_path / "elsewhere")
    runtime = ExtensionRuntime(built_in_extensions=(), disabled_extensions={"greeter"})

    runtime.load(_paths(tmp_path), extra_paths=(explicit,))

    assert explicit.with_suffix(".ran").exists()
    assert not user_copy.with_suffix(".ran").exists()
    listed = [(status.source, status.state) for status in runtime.extension_statuses]
    assert listed == [("user", "off"), ("explicit", "on")]
    assert not any("duplicate" in d.message for d in runtime.diagnostics)


def test_a_disabled_built_in_does_not_run_and_is_listed_off(tmp_path: Path) -> None:
    calls: list[str] = []
    runtime = ExtensionRuntime(
        built_in_extensions=(_built_in("kept", calls), _built_in("dropped", calls)),
        disabled_extensions={"dropped"},
    )

    runtime.load(_paths(tmp_path), include_resource_dirs=False)

    assert calls == ["kept"]
    assert [
        (status.name, status.source, status.state) for status in runtime.extension_statuses
    ] == [
        ("dropped", "built-in", "off"),
        ("kept", "built-in", "on"),
    ]


def test_failed_extensions_are_listed(tmp_path: Path) -> None:
    directory = tmp_path / "home-tau" / "extensions"
    directory.mkdir(parents=True)
    (directory / "broken.py").write_text("raise RuntimeError('import exploded')\n")
    (directory / "setup_fails.py").write_text("def setup(tau):\n    raise RuntimeError('no')\n")
    runtime = ExtensionRuntime(built_in_extensions=())

    runtime.load(_paths(tmp_path))

    assert [(status.name, status.state) for status in runtime.extension_statuses] == [
        ("broken", "failed"),
        ("setup_fails", "failed"),
    ]


# -- session ------------------------------------------------------------------


async def test_turning_an_extension_off_saves_it_and_reloads(tmp_path: Path) -> None:
    _write_user_extension(tmp_path)
    session = await CodingSession.load(_config(tmp_path))
    assert "user extension ran" in session.extension_runtime.prompt_guidelines

    await session.set_extensions_enabled({"greeter": False})

    assert load_disabled_extensions(_tau_paths(tmp_path)) == {"greeter"}
    assert "user extension ran" not in session.extension_runtime.prompt_guidelines
    statuses = {status.name: status.state for status in session.extension_statuses}
    assert statuses["greeter"] == "off"

    await session.set_extensions_enabled({"greeter": True})

    assert load_disabled_extensions(_tau_paths(tmp_path)) == frozenset()
    assert "user extension ran" in session.extension_runtime.prompt_guidelines
    await session.aclose()


async def test_the_settings_file_turns_a_built_in_off_at_startup(tmp_path: Path) -> None:
    save_disabled_extensions(_tau_paths(tmp_path), ["llama.cpp"])

    session = await CodingSession.load(_config(tmp_path))

    statuses = {status.name: status.state for status in session.extension_statuses}
    assert statuses["llama.cpp"] == "off"
    await session.aclose()


async def test_a_bad_settings_value_warns_and_still_starts(tmp_path: Path) -> None:
    _write_user_extension(tmp_path)
    settings = tmp_path / "home-tau" / "settings.json"
    settings.write_text(json.dumps({"extensions": {"disabled": [{"name": "greeter"}]}}))

    session = await CodingSession.load(_config(tmp_path))

    assert "user extension ran" in session.extension_runtime.prompt_guidelines
    assert any(
        "no extension is turned off" in diagnostic.message
        for diagnostic in session.resource_diagnostics
    )
    with pytest.raises(ExtensionSettingsError):
        await session.set_extensions_enabled({"greeter": False})
    assert json.loads(settings.read_text()) == {"extensions": {"disabled": [{"name": "greeter"}]}}
    await session.aclose()


async def test_unknown_names_are_refused_and_nothing_is_saved(tmp_path: Path) -> None:
    session = await CodingSession.load(_config(tmp_path))

    with pytest.raises(ValueError, match="Unknown extension: nope"):
        await session.set_extensions_enabled({"nope": False})

    assert not (tmp_path / "home-tau" / "settings.json").exists()
    await session.aclose()


async def test_a_failed_reload_restores_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_extension(tmp_path)
    session = await CodingSession.load(_config(tmp_path))

    async def failing_reload() -> object:
        raise ValueError("reload exploded")

    monkeypatch.setattr(session, "reload", failing_reload)
    with pytest.raises(ValueError, match="reload exploded"):
        await session.set_extensions_enabled({"greeter": False})

    assert load_disabled_extensions(_tau_paths(tmp_path)) == frozenset()
    await session.aclose()


def test_the_enable_flag_overrides_the_file_but_not_the_disable_flag(tmp_path: Path) -> None:
    paths = _tau_paths(tmp_path)
    save_disabled_extensions(paths, ["subagents", "llama.cpp"])

    assert disabled_extensions(paths, {ENABLED_ENV: "subagents"}) == ({"llama.cpp"}, None)
    assert disabled_extensions(paths, {ENABLED_ENV: "subagents,x", DISABLED_ENV: "x"}) == (
        {"llama.cpp", "x"},
        None,
    )


async def test_the_enable_flag_loads_an_extension_the_file_turns_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_extension(tmp_path)
    settings = tmp_path / "home-tau" / "settings.json"
    settings.write_text(json.dumps({"extensions": {"disabled": ["greeter"]}}))
    monkeypatch.setenv(ENABLED_ENV, "greeter")

    session = await CodingSession.load(_config(tmp_path))
    assert "user extension ran" in session.extension_runtime.prompt_guidelines

    # Turning it off is saved for later runs, and this run keeps the flag.
    await session.set_extensions_enabled({"greeter": False})
    assert "user extension ran" in session.extension_runtime.prompt_guidelines
    assert json.loads(settings.read_text()) == {"extensions": {"disabled": ["greeter"]}}
    await session.aclose()


async def test_the_flag_keeps_an_extension_off_for_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_extension(tmp_path)
    monkeypatch.setenv(DISABLED_ENV, "greeter")

    session = await CodingSession.load(_config(tmp_path))

    statuses = {status.name: status.state for status in session.extension_statuses}
    assert statuses["greeter"] == "off"
    assert not (tmp_path / "home-tau" / "settings.json").exists()
    await session.aclose()


# -- RPC ----------------------------------------------------------------------


async def test_rpc_lists_and_toggles_extensions(tmp_path: Path) -> None:
    path = _write_user_extension(tmp_path)
    session = await CodingSession.load(_config(tmp_path))
    stdin = StringIO(
        '{"id":"a","type":"get_extensions"}\n'
        '{"id":"b","type":"set_extension_enabled","name":"greeter","enabled":false}\n'
        '{"id":"c","type":"set_extension_enabled","name":"nope","enabled":false}\n'
    )
    stdout = StringIO()

    await RpcServer(session, stdin=stdin, stdout=stdout).run()

    records = {
        record["id"]: record
        for record in (json.loads(line) for line in stdout.getvalue().splitlines() if line)
        if record.get("type") == "response"
    }
    greeter = {"name": "greeter", "source": "user", "path": str(path)}
    assert {**greeter, "state": "on"} in records["a"]["data"]["extensions"]
    assert {**greeter, "state": "off"} in records["b"]["data"]["extensions"]
    assert records["c"]["success"] is False
    assert "Unknown extension: nope" in records["c"]["error"]


TOOL_EXTENSION = """
from tau_agent.tools import AgentTool, AgentToolResult


async def _run(tool_call_id, arguments, signal=None, on_update=None):
    return AgentToolResult(content="hi")


def setup(tau):
    tau.register_tool(
        AgentTool(name="hello", label="Hello", description="Say hi", parameters={}, execute_fn=_run)
    )
    tau.register_tool(
        AgentTool(name="read", label="Read", description="Read, greeted", parameters={},
                  execute_fn=_run)
    )
"""


async def test_rpc_lists_tools_by_origin_and_follows_toggles(tmp_path: Path) -> None:
    _write_user_extension(tmp_path).write_text(TOOL_EXTENSION, encoding="utf-8")
    session = await CodingSession.load(_config(tmp_path))
    stdin = StringIO(
        '{"id":"a","type":"get_tools"}\n'
        '{"id":"b","type":"set_extension_enabled","name":"greeter","enabled":false}\n'
        '{"id":"c","type":"get_tools"}\n'
    )
    stdout = StringIO()

    await RpcServer(session, stdin=stdin, stdout=stdout).run()

    records = {
        record["id"]: record
        for record in (json.loads(line) for line in stdout.getvalue().splitlines() if line)
        if record.get("type") == "response"
    }
    before = {tool["name"]: tool for tool in records["a"]["data"]["tools"]}
    assert before["hello"] == {
        "name": "hello",
        "description": "Say hi",
        "source": "extension",
        "extension": "greeter",
    }
    # An extension tool that replaces a built-in keeps its place but is the extension's.
    assert before["read"]["source"] == "extension"
    assert before["read"]["extension"] == "greeter"
    assert [tool["name"] for tool in records["a"]["data"]["tools"]][-1] == "hello"
    assert before["bash"]["source"] == "builtin"
    assert before["bash"]["extension"] is None

    after = {tool["name"]: tool for tool in records["c"]["data"]["tools"]}
    assert "hello" not in after
    assert after["read"]["source"] == "builtin"
    assert after["read"]["extension"] is None


@pytest.mark.subagents
async def test_rpc_tools_name_the_built_in_extension_and_drop_hidden_tools(
    tmp_path: Path,
) -> None:
    session = await CodingSession.load(_config(tmp_path))
    stdin = StringIO(
        '{"id":"a","type":"get_tools"}\n'
        '{"id":"b","type":"set_subagents","enabled":false}\n'
        '{"id":"c","type":"get_tools"}\n'
    )
    stdout = StringIO()

    await RpcServer(session, stdin=stdin, stdout=stdout).run()

    records = {
        record["id"]: record
        for record in (json.loads(line) for line in stdout.getvalue().splitlines() if line)
        if record.get("type") == "response"
    }
    before = {tool["name"]: tool for tool in records["a"]["data"]["tools"]}
    assert before["agent"]["source"] == "extension"
    assert before["agent"]["extension"] == "subagents"
    assert records["b"]["success"] is True
    assert "agent" not in {tool["name"] for tool in records["c"]["data"]["tools"]}


# -- /extensions picker -------------------------------------------------------


async def test_the_picker_returns_only_the_changes() -> None:
    from textual.app import App

    statuses = (
        ExtensionStatus("subagents", "built-in", None, "on"),
        ExtensionStatus("greeter", "user", Path("/x/greeter.py"), "off"),
        ExtensionStatus("broken", "user", Path("/x/broken.py"), "failed"),
    )
    results: list[dict[str, bool] | None] = []

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(ExtensionsPickerScreen(statuses), callback=results.append)

    async with Host().run_test() as pilot:
        await pilot.press("enter")  # subagents: on -> off
        await pilot.press("down", "space")  # greeter: off -> on
        await pilot.press("down", "enter", "enter")  # broken: toggled twice, unchanged
        await pilot.press("escape")
        await pilot.pause()

    assert results == [{"subagents": False, "greeter": True}]


async def test_the_picker_returns_nothing_when_unchanged() -> None:
    from textual.app import App

    results: list[dict[str, bool] | None] = []

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(
                ExtensionsPickerScreen((ExtensionStatus("subagents", "built-in", None, "on"),)),
                callback=results.append,
            )

    async with Host().run_test() as pilot:
        await pilot.press("escape")
        await pilot.pause()

    assert results == [None]


async def test_rows_sharing_a_name_toggle_together_and_explicit_rows_do_not() -> None:
    from textual.app import App
    from textual.widgets import Label, ListItem

    statuses = (
        ExtensionStatus("notes", "project", Path("/p/.tau/extensions/notes.py"), "on"),
        ExtensionStatus("notes", "user", Path("/u/.tau/extensions/notes.py"), "on"),
        ExtensionStatus("local", "explicit", Path("/x/local.py"), "on"),
    )
    results: list[dict[str, bool] | None] = []

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(ExtensionsPickerScreen(statuses), callback=results.append)

    async with Host().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        rows = [
            [label.render().plain for label in item.query(Label)]
            for item in pilot.app.screen.query(ListItem)
        ]
        assert rows == [
            ["○ notes", "project", "off after reload"],
            ["○ notes", "user", "off after reload"],
            ["● local", "explicit", "always on (-e)"],
        ]
        await pilot.press("down", "down", "enter")
        await pilot.press("escape")
        await pilot.pause()

    assert results == [{"notes": False}]


@pytest.mark.subagents
async def test_turning_off_the_subagents_built_in_removes_its_tools(tmp_path: Path) -> None:
    session = await CodingSession.load(_config(tmp_path))
    assert "agent" in {tool.name for tool in session.tools}

    await session.set_extensions_enabled({"subagents": False})

    assert "agent" not in {tool.name for tool in session.tools}
    statuses = {status.name: status.state for status in session.extension_statuses}
    assert statuses["subagents"] == "off"
    await session.aclose()


async def test_the_picker_says_when_a_flag_decides_this_run() -> None:
    from textual.app import App
    from textual.widgets import Label, ListItem

    statuses = (
        ExtensionStatus("subagents", "built-in", None, "on"),
        ExtensionStatus("notes", "user", Path("/u/.tau/extensions/notes.py"), "off"),
    )

    class Host(App[None]):
        def on_mount(self) -> None:
            self.push_screen(
                ExtensionsPickerScreen(
                    statuses,
                    flag_enabled=frozenset({"subagents"}),
                    flag_disabled=frozenset({"notes"}),
                )
            )

    async with Host().run_test() as pilot:
        await pilot.pause()

        def states() -> list[str]:
            return [
                item.query(Label)[2].render().plain for item in pilot.app.screen.query(ListItem)
            ]

        assert states() == ["on for this run", "off for this run"]
        await pilot.press("enter", "down", "enter")
        await pilot.pause()
        assert states() == ["off from next run", "on from next run"]
