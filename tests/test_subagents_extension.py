"""The built-in subagents extension: tools, nesting, background runs and the
headless (RPC) surface."""

import asyncio
import json
import queue
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import anyio
import pytest

import tau_coding.extensions.builtins.subagents as subagents
from pi_event_helpers import assistant_done, assistant_start
from tau_agent import AssistantMessage, ToolCall
from tau_agent.messages import AgentMessage, ToolResultMessage, assistant_content
from tau_agent.session import JsonlSessionStorage
from tau_agent.tools import AgentTool
from tau_coding import CodingSession, CodingSessionConfig, SessionManager, TauPaths
from tau_coding.extensions.api import CustomMessageView, MessageRenderOptions
from tau_coding.extensions.builtins.subagents.settings import (
    SubagentSettings,
    load_subagent_settings,
)
from tau_coding.resources import TauResourcePaths
from tau_coding.rpc import RpcServer

GUIDANCE = "Use `agent` to hand a self-contained task"

pytestmark = [pytest.mark.subagents, pytest.mark.anyio]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def default_subagent_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore subagent overrides in the developer's own environment."""
    monkeypatch.delenv("TAU_SUBAGENTS", raising=False)
    monkeypatch.delenv("TAU_SUBAGENTS_MAX_DEPTH", raising=False)


# -- a provider scripted per conversation ------------------------------------


@dataclass
class Call:
    key: str
    tools: list[str]
    system: str
    messages: list[AgentMessage]


class ScriptedProvider:
    """Replays streams chosen by each conversation's first user message.

    Parent and subagents share one provider; keying by the first prompt keeps
    concurrent conversations deterministic. An ``asyncio.Event`` in a stream
    pauses it until set (or until the run is cancelled).
    """

    def __init__(self, scripts: dict[str, list[list[object]]]) -> None:
        self.scripts = {key: list(streams) for key, streams in scripts.items()}
        self.calls: list[Call] = []

    def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list[AgentMessage],
        tools: list[AgentTool],
        signal: object | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[object]:
        key = _first_user_text(messages)
        self.calls.append(Call(key, [tool.name for tool in tools], system, list(messages)))
        streams = self.scripts.get(key) or []
        stream = streams.pop(0) if streams else _reply(f"(unscripted: {key})")

        def cancelled() -> bool:
            return bool(signal is not None and signal.is_cancelled())  # type: ignore[attr-defined]

        async def iterator() -> AsyncIterator[object]:
            for item in stream:
                if isinstance(item, asyncio.Event):
                    while not item.is_set():
                        if cancelled():
                            return
                        await asyncio.sleep(0.01)
                    continue
                if cancelled():
                    return
                yield item

        return iterator()

    def calls_for(self, key: str) -> list[Call]:
        return [call for call in self.calls if call.key == key]


def _first_user_text(messages: list[AgentMessage]) -> str:
    for message in messages:
        if getattr(message, "role", None) == "user":
            content = message.content  # type: ignore[union-attr]
            if isinstance(content, str):
                return content
            return "".join(getattr(block, "text", "") for block in content)
    return ""


def _reply(text: str) -> list[object]:
    return [assistant_start(model="fake"), assistant_done(AssistantMessage(content=text))]


def _tool_call(name: str, call_id: str = "call-1", **arguments: object) -> list[object]:
    call = ToolCall(id=call_id, name=name, arguments=arguments)
    return [
        assistant_start(model="fake"),
        assistant_done(AssistantMessage(content=assistant_content("", [call]))),
    ]


def _tool_calls(*calls: ToolCall) -> list[object]:
    return [
        assistant_start(model="fake"),
        assistant_done(AssistantMessage(content=assistant_content("", list(calls)))),
    ]


# -- sessions ------------------------------------------------------------------


@dataclass
class Parent:
    session: CodingSession
    events: list[tuple[str, dict[str, object]]]
    record_path: Path

    def named(self, name: str) -> list[dict[str, object]]:
        return [data for event, data in self.events if event == name]

    async def rpc(self, command: str, **params: object) -> object:
        handler = self.session.extension_runtime.rpc_command(command)
        assert handler is not None
        return await handler.handler(dict(params))  # type: ignore[arg-type]


def _resource_paths(tmp_path: Path) -> TauResourcePaths:
    return TauResourcePaths(
        root=tmp_path / "home-tau",
        cwd=tmp_path / "project",
        agents_root=tmp_path / "home-agents",
    )


async def _parent(
    tmp_path: Path,
    provider: ScriptedProvider,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: dict[str, object] | None = None,
) -> Parent:
    paths = _resource_paths(tmp_path)
    assert paths.cwd is not None
    paths.cwd.mkdir(parents=True, exist_ok=True)
    paths.root.mkdir(parents=True, exist_ok=True)
    if settings is not None:
        (paths.root / "settings.json").write_text(json.dumps({"subagents": settings}))

    async def load_child(request: subagents.ChildSessionRequest) -> CodingSession:
        assert request.session_file is not None
        return await CodingSession.load(
            CodingSessionConfig(
                provider=provider,
                model=request.model,
                storage=JsonlSessionStorage(request.session_file),
                cwd=request.cwd,
                resource_paths=TauResourcePaths(
                    root=request.paths.home,
                    cwd=request.cwd,
                    agents_root=request.paths.agents_home,
                    paths=request.paths,
                ),
                session_id=request.session_id,
                append_system_prompt=subagents.SUBAGENT_PROMPT,
                trust_override="approve" if request.project_trusted else "decline",
            )
        )

    monkeypatch.setattr(subagents, "load_child_session", load_child)
    manager = SessionManager(TauPaths(home=paths.root, agents_home=tmp_path / "home-agents"))
    record = manager.create_session(cwd=paths.cwd, model="fake")
    session = await CodingSession.load(
        CodingSessionConfig(
            provider=provider,
            model="fake",
            storage=JsonlSessionStorage(record.path),
            cwd=paths.cwd,
            resource_paths=paths,
            session_id=record.id,
            session_manager=manager,
        )
    )
    events: list[tuple[str, dict[str, object]]] = []
    session.extension_runtime.set_host_event_listener(
        lambda _extension, name, data: events.append((name, data))
    )
    await session.emit_pending_session_start()
    return Parent(session, events, record.path)


async def _run(session: CodingSession, prompt: str) -> None:
    async for _event in session.prompt(prompt):
        pass


def _tool_results(session: CodingSession) -> list[ToolResultMessage]:
    return [message for message in session.messages if isinstance(message, ToolResultMessage)]


async def _until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.01)


# -- tests -------------------------------------------------------------------------


async def test_tool_calls_update_the_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "notes.txt").write_text("hello\n")
    provider = ScriptedProvider(
        {
            "Read the notes": [
                _tool_call("agent", title="Read", task="Read notes.txt"),
                _reply("Done."),
            ],
            "Read notes.txt": [
                _tool_call("read", call_id="read-1", path=str(tmp_path / "notes.txt")),
                _reply("It says hello."),
            ],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    await _run(parent.session, "Read the notes")

    updates = parent.named("subagent_update")
    assert any(u["activity"] == "read" and u["toolCalls"] == 1 for u in updates)
    after = [u for u in updates if u["toolCalls"] == 1]
    assert after[-1]["activity"] is None
    assert parent.named("subagent_end")[0]["toolCalls"] == 1


async def test_foreground_subagent_returns_its_answer_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ScriptedProvider(
        {
            "Find the answer": [
                _tool_call("agent", title="Look it up", task="What is 6*7?"),
                _reply("The answer is 42."),
            ],
            "What is 6*7?": [_reply("42")],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    tool_names = [tool.name for tool in parent.session.tools]
    assert {"agent", "get_subagent_result", "steer_subagent"} <= set(tool_names)
    assert GUIDANCE in parent.session.system_prompt

    await _run(parent.session, "Find the answer")

    result = _tool_results(parent.session)[0]
    assert result.is_error is False
    assert result.content[0].text == "42"  # type: ignore[union-attr]
    start, end = parent.named("subagent_start")[0], parent.named("subagent_end")[0]
    run_id = start["id"]
    assert start["status"] == "queued" and start["depth"] == 1
    assert start["title"] == "Look it up" and start["toolCallId"] == "call-1"
    assert end["status"] == "done" and end["result"] == "42" and end["turns"] == 1
    assert [data["status"] for data in parent.named("subagent_update")][0] == "running"
    forwarded = [data for data in parent.named("subagent_event") if data["id"] == run_id]
    assert any(data["event"]["type"] == "message_end" for data in forwarded)  # type: ignore[index]

    # The transcript and a summary sit next to the main session file.
    session_file = Path(str(end["sessionFile"]))
    assert session_file.parent == parent.record_path.parent / f"{parent.record_path.stem}.subagents"
    assert session_file.exists()
    sidecar = json.loads(session_file.with_suffix(".json").read_text())
    assert sidecar["status"] == "done" and sidecar["title"] == "Look it up"
    # The subagent prompt is appended to its system prompt.
    assert subagents.SUBAGENT_PROMPT in provider.calls_for("What is 6*7?")[0].system

    messages = await parent.rpc("get_subagent_messages", subagentId=run_id)
    roles = [message["role"] for message in messages["messages"]]  # type: ignore[index]
    assert roles == ["user", "assistant"]
    listed = await parent.rpc("get_subagents")
    assert listed["enabled"] is True and listed["maxDepth"] == 2  # type: ignore[index]
    assert [item["id"] for item in listed["subagents"]] == [run_id]  # type: ignore[index]
    await parent.session.aclose()


async def test_nesting_stops_at_max_depth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ScriptedProvider(
        {
            "Top": [_tool_call("agent", title="One", task="Level one"), _reply("top done")],
            "Level one": [_tool_call("agent", title="Two", task="Level two"), _reply("one done")],
            "Level two": [_reply("two done")],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)

    await _run(parent.session, "Top")

    assert "agent" in provider.calls_for("Top")[0].tools
    assert "agent" in provider.calls_for("Level one")[0].tools
    assert "agent" not in provider.calls_for("Level two")[0].tools
    starts = parent.named("subagent_start")
    assert [start["depth"] for start in starts] == [1, 2]
    assert starts[1]["parentId"] == starts[0]["id"]
    assert [end["status"] for end in parent.named("subagent_end")] == ["done", "done"]
    # Every level keeps its transcript in the main session's folder.
    folder = parent.record_path.parent / f"{parent.record_path.stem}.subagents"
    assert len(list(folder.glob("*.jsonl"))) == 2
    await parent.session.aclose()


async def test_depth_one_hides_tools_from_subagents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAU_SUBAGENTS_MAX_DEPTH", "1")
    provider = ScriptedProvider(
        {"Top": [_tool_call("agent", title="One", task="Level one"), _reply("done")]}
    )
    parent = await _parent(tmp_path, provider, monkeypatch)

    await _run(parent.session, "Top")

    assert "agent" not in provider.calls_for("Level one")[0].tools
    assert GUIDANCE not in provider.calls_for("Level one")[0].system
    await parent.session.aclose()


async def test_turning_off_hides_tools_and_set_subagents_restores_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAU_SUBAGENTS", "0")
    parent = await _parent(tmp_path, ScriptedProvider({}), monkeypatch)
    assert "agent" not in [tool.name for tool in parent.session.tools]
    assert "Delegate a task to a subagent" not in parent.session.system_prompt
    assert GUIDANCE not in parent.session.system_prompt

    state = await parent.rpc("set_subagents", enabled=True, maxDepth=9)

    assert state == {"enabled": True, "maxDepth": 3, "maxConcurrent": 4}
    assert "agent" in [tool.name for tool in parent.session.tools]
    assert "Delegate a task to a subagent" in parent.session.system_prompt
    assert GUIDANCE in parent.session.system_prompt
    assert parent.named("subagents_settings")[-1]["enabled"] is True

    await parent.rpc("set_subagents", enabled=False)
    assert "agent" not in [tool.name for tool in parent.session.tools]
    assert GUIDANCE not in parent.session.system_prompt
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        await parent.rpc("set_subagents", enabled="yes")
    await parent.session.aclose()


async def test_background_subagents_queue_beyond_the_concurrency_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Start both": [
                _tool_calls(
                    ToolCall(
                        id="a",
                        name="agent",
                        arguments={"title": "A", "task": "Task A", "background": True},
                    ),
                    ToolCall(
                        id="b",
                        name="agent",
                        arguments={"title": "B", "task": "Task B", "background": True},
                    ),
                ),
                _reply("Started both."),
            ],
            "Task A": [[gate, *_reply("A done")]],
            "Task B": [_reply("B done")],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch, settings={"maxConcurrent": 1})

    await _run(parent.session, "Start both")

    results = _tool_results(parent.session)
    assert all("Started background subagent" in r.content[0].text for r in results)  # type: ignore[union-attr]
    await _until(lambda: any(d["status"] == "running" for d in parent.named("subagent_update")))
    listed = await parent.rpc("get_subagents")
    statuses = sorted(item["status"] for item in listed["subagents"])  # type: ignore[index]
    assert statuses == ["queued", "running"]

    gate.set()
    await _until(lambda: len(parent.named("subagent_end")) == 2)
    assert {end["status"] for end in parent.named("subagent_end")} == {"done"}
    # Both notifications wait for the parent's next run (no host turn path here).
    assert parent.session.queued_message_count == 2
    await parent.session.aclose()


class QueueStdin:
    """A blocking stdin the test feeds one line at a time."""

    def __init__(self) -> None:
        self._lines: queue.Queue[str] = queue.Queue()

    def send(self, record: dict[str, object]) -> None:
        self._lines.put(json.dumps(record) + "\n")

    def close(self) -> None:
        self._lines.put("")

    def readline(self) -> str:
        return self._lines.get()


def _records(stdout: StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line]


def _extension_events(stdout: StringIO, name: str) -> list[dict[str, object]]:
    return [
        record["data"]  # type: ignore[misc]
        for record in _records(stdout)
        if record["type"] == "extension_event" and record["event"] == name
    ]


def _settled(stdout: StringIO) -> int:
    return sum(record["type"] == "agent_settled" for record in _records(stdout))


async def test_rpc_background_subagent_notification_starts_a_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Start research": [
                _tool_call("agent", title="Slow", task="Slow task", background=True),
                _reply("Started it."),
                _reply("Background said: slow result"),
            ],
            "Slow task": [[gate, *_reply("slow result")]],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    stdin, stdout = QueueStdin(), StringIO()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(RpcServer(parent.session, stdin=stdin, stdout=stdout).run)
        try:
            stdin.send({"id": "p", "type": "prompt", "message": "Start research"})
            await _until(lambda: _settled(stdout) == 1)
            assert _extension_events(stdout, "subagent_start")[0]["background"] is True

            gate.set()
            await _until(lambda: _settled(stdout) == 2)
        finally:
            # A failed check must not leave the server blocked on stdin.
            stdin.close()

    end = _extension_events(stdout, "subagent_end")[0]
    assert end["status"] == "done" and end["result"] == "slow result"
    notification = provider.calls_for("Start research")[2].messages[-1]
    assert notification.role == "custom"  # type: ignore[union-attr]
    assert notification.custom_type == subagents.NOTIFICATION_TYPE  # type: ignore[union-attr]
    assert "<status>done</status>" in notification.text  # type: ignore[union-attr]
    assert "slow result" in notification.text  # type: ignore[union-attr]


async def test_rpc_stop_ends_a_foreground_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    never = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Do it": [_tool_call("agent", title="Stuck", task="Never ends"), _reply("ok")],
            "Never ends": [[never, *_reply("unreachable")]],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    stdin, stdout = QueueStdin(), StringIO()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(RpcServer(parent.session, stdin=stdin, stdout=stdout).run)
        try:
            stdin.send({"id": "p", "type": "prompt", "message": "Do it"})
            await _until(lambda: bool(_extension_events(stdout, "subagent_update")))
            run_id = _extension_events(stdout, "subagent_start")[0]["id"]
            await _until(lambda: bool(provider.calls_for("Never ends")))
            stdin.send({"id": "bad", "type": "stop_subagent", "subagentId": "nope"})
            stdin.send({"id": "stop", "type": "stop_subagent", "subagentId": run_id})
            await _until(lambda: _settled(stdout) == 1)
        finally:
            # A failed check must not leave the server blocked on stdin.
            stdin.close()

    stop_responses = [
        record
        for record in _records(stdout)
        if record["type"] == "response" and record["command"] == "stop_subagent"
    ]
    assert stop_responses[0]["success"] is False
    assert stop_responses[0]["error"] == "Unknown subagent: nope"
    assert stop_responses[1]["success"] is True
    assert stop_responses[1]["data"]["id"] == run_id  # type: ignore[index]
    end = _extension_events(stdout, "subagent_end")[0]
    assert end["status"] == "stopped"
    result = _tool_results(parent.session)[0]
    assert result.is_error is True
    assert "stopped" in result.content[0].text  # type: ignore[union-attr]


async def test_rpc_steer_reaches_a_running_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Go": [_tool_call("agent", title="Worker", task="Work"), _reply("finished")],
            "Work": [[gate, *_reply("first pass")], _reply("checked Y too")],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    task = asyncio.ensure_future(_run(parent.session, "Go"))
    await _until(lambda: bool(provider.calls_for("Work")))
    run_id = parent.named("subagent_start")[0]["id"]

    summary = await parent.rpc("steer_subagent", subagentId=run_id, message="Also check Y")
    gate.set()
    await task

    assert summary["status"] == "running"  # type: ignore[index]
    second = provider.calls_for("Work")[1]
    assert any("Also check Y" in str(message) for message in second.messages)
    assert _tool_results(parent.session)[0].content[0].text == "checked Y too"  # type: ignore[union-attr]
    with pytest.raises(ValueError, match="already finished"):
        await parent.rpc("steer_subagent", subagentId=run_id, message="late")
    await parent.session.aclose()


async def test_get_subagent_result_waits_and_suppresses_the_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ScriptedProvider(
        {
            "Plan": [
                _tool_call("agent", "c1", title="Bg", task="Background job", background=True),
                [],  # replaced below once the id is known
                _reply("All done."),
            ],
            "Background job": [_reply("job output")],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    original = provider.stream_response

    def stream_response(**kwargs: object) -> AsyncIterator[object]:
        if _first_user_text(kwargs["messages"]) == "Plan" and len(provider.calls_for("Plan")) == 1:  # type: ignore[arg-type]
            run_id = parent.named("subagent_start")[0]["id"]
            provider.scripts["Plan"][0] = _tool_call(
                "get_subagent_result", "c2", id=run_id, wait=True
            )
        return original(**kwargs)  # type: ignore[arg-type]

    provider.stream_response = stream_response  # type: ignore[method-assign]

    await _run(parent.session, "Plan")

    results = _tool_results(parent.session)
    assert results[1].content[0].text == "job output"  # type: ignore[union-attr]
    assert parent.session.queued_message_count == 0
    await parent.session.aclose()


async def test_unknown_or_foreign_ids_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ScriptedProvider(
        {
            "Check": [
                _tool_call("get_subagent_result", id="nope"),
                _reply("ok"),
            ]
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)

    await _run(parent.session, "Check")

    assert _tool_results(parent.session)[0].is_error is True
    with pytest.raises(ValueError, match="Unknown subagent"):
        await parent.rpc("stop_subagent", subagentId="nope")
    await parent.session.aclose()


async def test_shutdown_stops_running_subagents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    never = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Leave": [
                _tool_call("agent", title="Stuck", task="Forever", background=True),
                _reply("bye"),
            ],
            "Forever": [[never, *_reply("unreachable")]],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    await _run(parent.session, "Leave")
    await _until(lambda: bool(provider.calls_for("Forever")))

    await parent.session.aclose()

    assert parent.named("subagent_end")[0]["status"] == "stopped"
    assert not subagents._TREES.get(parent.session.session_id or "")


def test_settings_resolve_file_then_environment(tmp_path: Path) -> None:
    paths = TauPaths(home=tmp_path, agents_home=tmp_path / "agents")
    assert load_subagent_settings(paths, {}) == SubagentSettings()

    (tmp_path / "settings.json").write_text(
        json.dumps({"subagents": {"enabled": False, "maxDepth": 7, "maxConcurrent": 2}})
    )
    assert load_subagent_settings(paths, {}) == SubagentSettings(
        enabled=False, max_depth=3, max_concurrent=2
    )
    assert load_subagent_settings(
        paths, {"TAU_SUBAGENTS": "1", "TAU_SUBAGENTS_MAX_DEPTH": "1"}
    ) == SubagentSettings(enabled=True, max_depth=1, max_concurrent=2)

    (tmp_path / "settings.json").write_text("{not json")
    assert load_subagent_settings(paths, {"TAU_SUBAGENTS": "off"}).enabled is False


async def test_background_notification_survives_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Start": [
                _tool_call("agent", title="Slow", task="Slow task", background=True),
                _reply("Started."),
            ],
            "Slow task": [[gate, *_reply("slow result")]],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch)
    delivered: list[str] = []
    parent.session.extension_runtime.set_turn_requested_callback(
        lambda content, _type, _details: delivered.append(content)
    )
    await _run(parent.session, "Start")
    await _until(lambda: bool(provider.calls_for("Slow task")))

    await parent.session.reload()
    gate.set()
    await _until(lambda: bool(delivered))

    assert "<status>done</status>" in delivered[0]
    assert "slow result" in delivered[0]
    await parent.session.aclose()


async def test_a_queued_run_waits_for_a_slot_and_starts_after_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    provider = ScriptedProvider(
        {
            "Two": [
                _tool_calls(
                    ToolCall(
                        id="a",
                        name="agent",
                        arguments={"title": "A", "task": "Task A", "background": True},
                    ),
                    ToolCall(
                        id="b",
                        name="agent",
                        arguments={"title": "B", "task": "Task B", "background": True},
                    ),
                ),
                _reply("Started both."),
            ],
            "Task A": [[gate, *_reply("a done")]],
            "Task B": [_reply("b done")],
        }
    )
    parent = await _parent(tmp_path, provider, monkeypatch, settings={"maxConcurrent": 1})
    await _run(parent.session, "Two")
    await _until(lambda: bool(provider.calls_for("Task A")))

    await parent.session.reload()
    gate.set()
    await _until(lambda: len(parent.named("subagent_end")) == 2)

    assert {end["status"] for end in parent.named("subagent_end")} == {"done"}
    await parent.session.aclose()


async def test_continue_queued_runs_messages_left_by_an_ending_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ScriptedProvider({"Hi": [_reply("hello"), _reply("got it")]})
    parent = await _parent(tmp_path, provider, monkeypatch)
    await _run(parent.session, "Hi")
    assert parent.session.continue_queued() is None

    # As if delivered after the run's last follow-up check.
    parent.session.queue_follow_up_message("late news", custom_type="note")
    queued = parent.session.continue_queued()
    assert queued is not None
    async for _event in queued:
        pass

    assert parent.session.queued_message_count == 0
    last_call = provider.calls_for("Hi")[-1]
    assert getattr(last_call.messages[-1], "custom_type", None) == "note"
    await parent.session.aclose()


async def test_new_session_rebuilds_hidden_tools_from_its_own_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ScriptedProvider({})
    parent = await _parent(tmp_path, provider, monkeypatch, settings={"enabled": False})
    old_read = next(tool for tool in parent.session.tools if tool.name == "read")
    assert "agent" not in [tool.name for tool in parent.session.tools]

    await parent.session.new_session()
    await parent.rpc("set_subagents", enabled=True)

    names = [tool.name for tool in parent.session.tools]
    assert "agent" in names
    new_read = next(tool for tool in parent.session.tools if tool.name == "read")
    assert new_read is not old_read
    await parent.session.aclose()


async def test_subagents_keep_the_parent_tool_allowlist(tmp_path: Path) -> None:
    request = subagents.ChildSessionRequest(
        session_id="child",
        session_file=None,
        cwd=tmp_path,
        paths=TauPaths(home=tmp_path / "home", agents_home=tmp_path / "agents"),
        provider_name="openai",
        model="gpt-4.1-mini",
        thinking_level="off",
        inference_provider=None,
        inference_provider_mode="automatic",
        project_trusted=False,
        allowed_tool_names=frozenset({"read"}),
    )
    monkeypatch_env = {"OPENAI_API_KEY": "sk-test", "HOME": str(tmp_path)}
    with pytest.MonkeyPatch.context() as patch:
        for key, value in monkeypatch_env.items():
            patch.setenv(key, value)
        session = await subagents.load_child_session(request)
    try:
        assert {tool.name for tool in session.tools} <= {"read", *subagents.TOOL_NAMES}
        assert "bash" not in {tool.name for tool in session.tools}
    finally:
        await session.aclose()


async def test_the_extension_renders_its_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = await _parent(tmp_path, ScriptedProvider({}), monkeypatch)
    view = _notification("done", "Slow", "slow result")

    card = parent.session.extension_runtime.render_custom_message(
        view.custom_type, view.content, view.details, False
    )
    await parent.session.aclose()

    assert (
        card == "[green]✓[/green] [bold]Subagent finished[/bold] [dim]·[/dim] Slow\n  slow result"
    )


def _notification(status: str, title: str, result: str) -> CustomMessageView:
    content = (
        f"<task-notification>\n<id>sub-1</id>\n<title>{title}</title>\n<status>{status}"
        f"</status>\n<result>\n{result}\n</result>\n</task-notification>"
    )
    details = {"id": "sub-1", "title": title, "status": status}
    return CustomMessageView(subagents.NOTIFICATION_TYPE, content, details)


def test_notification_card_previews_the_answer_until_expanded() -> None:
    view = _notification("done", "Survey", "one\ntwo\nthree\nfour\nfive")

    collapsed = subagents.render_notification(view, MessageRenderOptions(expanded=False))
    expanded = subagents.render_notification(view, MessageRenderOptions(expanded=True))

    assert collapsed.splitlines() == [
        "[green]✓[/green] [bold]Subagent finished[/bold] [dim]·[/dim] Survey",
        "  one",
        "  two",
        "  three",
        "  [dim]… 2 more lines (Ctrl+O to expand)[/dim]",
    ]
    assert expanded.splitlines()[1:] == ["  one", "  two", "  three", "  four", "  five"]


def test_notification_card_escapes_markup_and_marks_failures() -> None:
    view = _notification("failed", "[bold]x", "Error: [red]boom[/red]")

    card = subagents.render_notification(view, MessageRenderOptions())

    assert card.splitlines() == [
        "[red]✗[/red] [bold]Subagent failed[/bold] [dim]·[/dim] \\[bold]x",
        "  Error: \\[red]boom\\[/red]",
    ]


def test_notification_card_falls_back_to_the_raw_text() -> None:
    view = CustomMessageView(subagents.NOTIFICATION_TYPE, "not the usual shape", None)

    card = subagents.render_notification(view, MessageRenderOptions())

    assert card.splitlines() == [
        "[dim]•[/dim] [bold]Subagent finished[/bold] [dim]·[/dim] Subagent",
        "  not the usual shape",
    ]
