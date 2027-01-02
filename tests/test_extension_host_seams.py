"""Host seams extensions use for headless work: events, RPC commands,
background tasks and hidden tools."""

import json
from io import StringIO
from pathlib import Path

import pytest

from pi_event_helpers import assistant_done, assistant_start
from tau_agent import AssistantMessage
from tau_agent.session import JsonlSessionStorage
from tau_ai import FakeProvider
from tau_coding import CodingSession, CodingSessionConfig, TauResourcePaths
from tau_coding.cli import run_print_mode
from tau_coding.rpc import RpcServer


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _paths(tmp_path: Path) -> TauResourcePaths:
    return TauResourcePaths(
        root=tmp_path / "home-tau",
        cwd=tmp_path / "project",
        agents_root=tmp_path / "home-agents",
    )


def _write_extension(paths: TauResourcePaths, body: str) -> None:
    directory = paths.root / "extensions"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "seams.py").write_text(body, encoding="utf-8")


async def _session(
    tmp_path: Path, provider: FakeProvider, body: str | None = None
) -> CodingSession:
    paths = _paths(tmp_path)
    if body is not None:
        _write_extension(paths, body)
    assert paths.cwd is not None
    paths.cwd.mkdir(parents=True, exist_ok=True)
    return await CodingSession.load(
        CodingSessionConfig(
            provider=provider,
            model="fake",
            storage=JsonlSessionStorage(tmp_path / "session.jsonl"),
            cwd=paths.cwd,
            resource_paths=paths,
        )
    )


def _reply(text: str) -> list[object]:
    return [assistant_start(model="fake"), assistant_done(AssistantMessage(content=text))]


RPC_EXTENSION = """
async def ping(params):
    TAU.emit_event("pinged", {"value": params.get("value")})
    return {"pong": params}


async def fail(params):
    raise ValueError("nope")


def setup(tau):
    global TAU
    TAU = tau
    tau.register_rpc_command("ping", ping)
    tau.register_rpc_command("fail", fail)
    # Built-in commands always win over an extension of the same name.
    tau.register_rpc_command("get_state", fail)
"""


@pytest.mark.anyio
async def test_rpc_dispatches_extension_commands_and_events(tmp_path: Path) -> None:
    session = await _session(tmp_path, FakeProvider([]), RPC_EXTENSION)
    stdin = StringIO(
        '{"id":"1","type":"ping","value":3}\n'
        '{"id":"2","type":"fail"}\n'
        '{"id":"3","type":"get_state"}\n'
        '{"id":"4","type":"missing"}\n'
    )
    stdout = StringIO()

    await RpcServer(session, stdin=stdin, stdout=stdout).run()

    records = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert records[0] == {
        "type": "extension_event",
        "extension": "seams",
        "event": "pinged",
        "data": {"value": 3},
    }
    assert records[1] == {
        "type": "response",
        "command": "ping",
        "success": True,
        "id": "1",
        "data": {"pong": {"value": 3}},
    }
    assert records[2]["success"] is False and records[2]["error"] == "nope"
    assert records[3]["command"] == "get_state" and records[3]["success"] is True
    assert "model" in records[3]["data"]
    assert records[4]["success"] is False
    assert records[4]["error"] == "Unknown command: missing"


BACKGROUND_EXTENSION = """
import asyncio


def setup(tau):
    async def later():
        await asyncio.sleep(0.05)
        tau.send_user_message("background finished")

    async def on_agent_end(event, ctx):
        if not STARTED:
            STARTED.append(True)
            tau.run_in_background(later())

    tau.on("agent_end", on_agent_end)


STARTED = []
"""


@pytest.mark.anyio
async def test_print_mode_waits_for_background_work_and_its_turns(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    provider = FakeProvider([_reply("first"), _reply("second")])
    paths = _paths(tmp_path)
    _write_extension(paths, BACKGROUND_EXTENSION)
    assert paths.cwd is not None
    paths.cwd.mkdir(parents=True)

    ok = await run_print_mode(
        prompt="hi",
        model="fake",
        cwd=paths.cwd,
        provider=provider,
        resource_paths=paths,
    )

    assert ok is True
    # Text mode prints the final answer, which came from the background turn.
    assert capsys.readouterr().out == "second\n"
    assert len(provider.calls) == 2
    assert "background finished" in str(provider.calls[1][2][-1])


@pytest.mark.anyio
async def test_json_print_mode_prints_extension_events(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from tau_coding.rendering import PrintOutputMode

    body = """
def setup(tau):
    tau.on("agent_end", lambda event, ctx: tau.emit_event("done", {"ok": True}))
"""
    paths = _paths(tmp_path)
    _write_extension(paths, body)
    assert paths.cwd is not None
    paths.cwd.mkdir(parents=True)

    await run_print_mode(
        prompt="hi",
        model="fake",
        cwd=paths.cwd,
        provider=FakeProvider([_reply("hello")]),
        resource_paths=paths,
        output=PrintOutputMode.json,
    )

    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {
        "type": "extension_event",
        "extension": "seams",
        "event": "done",
        "data": {"ok": True},
    } in records


@pytest.mark.anyio
async def test_disabled_tools_hide_from_model_and_survive_reload(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("one"), _reply("two")])
    session = await _session(tmp_path, provider, "def setup(api):\n    pass\n")
    assert "bash" in [tool.name for tool in session.tools]
    assert "- bash:" in session.system_prompt

    session.set_disabled_tool_names("seams", frozenset({"bash"}))
    async for _event in session.prompt("hi"):
        pass

    assert "bash" not in [tool.name for tool in session.tools]
    assert "- bash:" not in session.system_prompt
    assert "bash" not in [tool.name for tool in provider.calls[0][3]]

    await session.reload()
    assert "bash" not in [tool.name for tool in session.tools]

    session.set_disabled_tool_names("seams", frozenset())
    assert "bash" in [tool.name for tool in session.tools]
    assert "- bash:" in session.system_prompt
    async for _event in session.prompt("again"):
        pass
    assert "bash" in [tool.name for tool in provider.calls[1][3]]
    await session.aclose()


@pytest.mark.anyio
async def test_extension_disabled_tools_union_by_owner(tmp_path: Path) -> None:
    body = """
def setup(tau):
    tau.on("session_start", lambda event, ctx: tau.set_disabled_tools(["edit"]))
"""
    session = await _session(tmp_path, FakeProvider([]), body)
    await session.emit_pending_session_start()
    session.set_disabled_tool_names("other", frozenset({"write"}))

    assert [tool.name for tool in session.tools] == ["read", "bash"]
    assert session.disabled_tool_names == frozenset({"edit", "write"})
    await session.aclose()


@pytest.mark.anyio
async def test_reload_drops_hiding_by_removed_extensions(tmp_path: Path) -> None:
    session = await _session(tmp_path, FakeProvider([]), "def setup(api):\n    pass\n")
    session.set_disabled_tool_names("seams", frozenset({"bash"}))
    assert "bash" not in [tool.name for tool in session.tools]

    (_paths(tmp_path).root / "extensions" / "seams.py").unlink()
    await session.reload()

    assert session.disabled_tool_names == frozenset()
    assert "bash" in [tool.name for tool in session.tools]
    assert "- bash:" in session.system_prompt
