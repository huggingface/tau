"""The `suggest_prompt` RPC command: what the user might send next, leaving no trace."""

from __future__ import annotations

import json
import queue
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path

import anyio
import pytest

from pi_event_helpers import assistant_done, assistant_error, assistant_start, tool_call_end
from tau_agent import AgentTool, AssistantMessage, ToolCall, Usage
from tau_agent.messages import AgentMessage
from tau_agent.provider import CancellationToken
from tau_agent.session import JsonlSessionStorage
from tau_ai import FakeProvider
from tau_ai.events import AssistantMessageEvent
from tau_coding import (
    CodingSession,
    CodingSessionConfig,
    OpenAICompatibleProviderConfig,
    ProviderSettings,
    SessionManager,
    TauPaths,
)
from tau_coding.provider_config import ProviderModelMetadata
from tau_coding.rpc import RpcServer
from tau_coding.session import PROMPT_SUGGESTION_REQUEST, _sanitize_prompt_suggestion

pytestmark = pytest.mark.anyio

Script = list[AssistantMessageEvent]


def _reply(text: str, usage: Usage | None = None) -> Script:
    message = AssistantMessage(content=text, model="fake", usage=usage or Usage())
    return [assistant_start(model="fake"), assistant_done(message)]


class HeldProvider(FakeProvider):
    """Replays scripts, holding every suggestion request until `release` is set."""

    def __init__(self, scripts: list[Script]) -> None:
        super().__init__(scripts)
        self.release = anyio.Event()
        self.suggesting = 0
        self.cancelled = 0

    def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list[AgentMessage],
        tools: list[AgentTool],
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[AssistantMessageEvent]:
        source = super().stream_response(
            model=model,
            system=system,
            messages=messages,
            tools=tools,
            signal=signal,
            session_id=session_id,
        )
        held = messages[-1].text == PROMPT_SUGGESTION_REQUEST  # type: ignore[union-attr]

        async def iterator() -> AsyncIterator[AssistantMessageEvent]:
            if held:
                self.suggesting += 1
                try:
                    await self.release.wait()
                except anyio.get_cancelled_exc_class():
                    self.cancelled += 1
                    raise
            async for event in source:
                yield event

        return iterator()


class QueueStdin:
    """A blocking stdin the test feeds one record at a time."""

    def __init__(self) -> None:
        self._lines: queue.Queue[str] = queue.Queue()

    def readline(self) -> str:
        return self._lines.get()

    def send(self, line: str) -> None:
        self._lines.put(line)


class Client:
    def __init__(self, session: CodingSession) -> None:
        self.session = session
        self.stdin = QueueStdin()
        self.stdout = StringIO()

    def send(self, request_id: str, command: str, **fields: object) -> None:
        self.stdin.send(json.dumps({"id": request_id, "type": command, **fields}) + "\n")

    @property
    def records(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.stdout.getvalue().split("\n") if line]

    def responses(self, request_id: str) -> list[dict[str, object]]:
        return [record for record in self.records if record.get("id") == request_id]

    async def response(self, request_id: str) -> dict[str, object]:
        await _until(lambda: bool(self.responses(request_id)))
        (response,) = self.responses(request_id)
        return response

    async def call(self, request_id: str, command: str, **fields: object) -> dict[str, object]:
        self.send(request_id, command, **fields)
        return await self.response(request_id)

    async def prompt(self, message: str) -> None:
        settled = self.settled
        self.send(f"prompt-{settled}", "prompt", message=message)
        await _until(lambda: self.settled > settled)

    @property
    def settled(self) -> int:
        return sum(record["type"] == "agent_settled" for record in self.records)


async def _until(predicate: Callable[[], bool]) -> None:
    with anyio.fail_after(5):
        while not predicate():
            await anyio.sleep(0.005)


@asynccontextmanager
async def _serve(session: CodingSession) -> AsyncIterator[Client]:
    client = Client(session)
    server = RpcServer(session, stdin=client.stdin, stdout=client.stdout)  # type: ignore[arg-type]
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server.run)
        try:
            yield client
        finally:
            # A failed check must not leave the server blocked on stdin.
            client.stdin.send("")


async def _session(tmp_path: Path, provider: FakeProvider, **config: object) -> CodingSession:
    return await CodingSession.load(
        CodingSessionConfig(
            **{
                "provider": provider,
                "model": "fake",
                "system": "You are Tau.",
                "storage": JsonlSessionStorage(tmp_path / "session.jsonl"),
                "cwd": tmp_path,
                **config,
            }  # type: ignore[arg-type]
        )
    )


async def test_suggestion_repeats_the_conversation_request(tmp_path: Path) -> None:
    usage = Usage(input=12, output=4, cache_read=900, total_tokens=916)
    provider = FakeProvider([_reply("Done. Run the tests?"), _reply("Yes, run them", usage)])
    session = await _session(tmp_path, provider, session_id="session-1")

    async with _serve(session) as client:
        await client.prompt("Fix the bug")
        response = await client.call("s", "suggest_prompt")

    assert response == {
        "type": "response",
        "command": "suggest_prompt",
        "success": True,
        "id": "s",
        "data": {
            "suggestion": "Yes, run them",
            "usage": usage.model_dump(mode="json", by_alias=True),
        },
    }
    # The same model, system prompt, tools, transcript and cache key as the reply's
    # own request, so the provider's prompt cache applies.
    (model, system, messages, tools), suggestion = provider.calls
    assert suggestion[:2] == (model, system)
    assert suggestion[3] == tools and tools
    assert suggestion[2][: len(messages)] == messages
    assert [message.role for message in suggestion[2]] == ["user", "assistant", "user"]
    assert provider.session_ids == ["session-1", "session-1"]


async def test_suggestion_usage_includes_a_known_cost(tmp_path: Path) -> None:
    usage = Usage(input=1_000_000, output=1_000_000, cache_read=1_000_000, total_tokens=3_000_000)
    provider = FakeProvider([_reply("Hi"), _reply("Go on", usage)])
    config = OpenAICompatibleProviderConfig(
        name="local",
        base_url="http://localhost:1234/v1",
        models=("fake",),
        default_model="fake",
        model_metadata={
            "fake": ProviderModelMetadata(cost={"input": 1.0, "output": 2.0, "cacheRead": 0.5})
        },
    )
    session = await _session(
        tmp_path,
        provider,
        provider_name="local",
        provider_settings=ProviderSettings(default_provider="local", providers=(config,)),
    )

    async with _serve(session) as client:
        await client.prompt("Hello")
        response = await client.call("s", "suggest_prompt")

    assert response["data"]["usage"]["cost"] == {  # type: ignore[index]
        "input": 1.0,
        "output": 2.0,
        "cacheRead": 0.5,
        "cacheWrite": 0.0,
        "total": 3.5,
    }


async def test_suggestion_leaves_no_trace(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("Hello"), _reply("Tell me more")])
    manager = SessionManager(TauPaths(home=tmp_path / ".tau", agents_home=tmp_path / ".agents"))
    record = manager.create_session(cwd=tmp_path, model="fake", title="Named")
    session = await _session(
        tmp_path,
        provider,
        storage=JsonlSessionStorage(record.path),
        session_id=record.id,
        session_manager=manager,
    )

    async with _serve(session) as client:
        await client.prompt("Hi")
        file_before = record.path.read_bytes()
        index_before = manager.get_session(record.id)
        messages_before = session.messages
        entries_before = await session.session_entries()
        records_before = client.records
        events: list[object] = []
        session._harness.subscribe(events.append)

        response = await client.call("s", "suggest_prompt")

        assert response["data"]["suggestion"] == "Tell me more"  # type: ignore[index]
        assert client.records == [*records_before, response]
        assert events == []
        assert session.messages == messages_before
        assert await session.session_entries() == entries_before
        assert record.path.read_bytes() == file_before
        assert manager.get_session(record.id) == index_before


async def test_suggestion_does_not_record_a_routed_provider(tmp_path: Path) -> None:
    class RoutedProvider(FakeProvider):
        def stream_response(self, **kwargs: object) -> AsyncIterator[AssistantMessageEvent]:
            source = super().stream_response(**kwargs)  # type: ignore[arg-type]

            async def iterator() -> AsyncIterator[AssistantMessageEvent]:
                route = f"route-{len(self.calls)}"
                session._observe_response_headers({"x-inference-provider": route})
                async for event in source:
                    yield event

            return iterator()

    provider = RoutedProvider([_reply("Hello"), _reply("Go on")])
    session = await _session(tmp_path, provider, provider_name="huggingface")

    async with _serve(session) as client:
        await client.prompt("Hi")
        assert session.inference_provider == "route-1"
        await client.call("s", "suggest_prompt")

    assert len(provider.calls) == 2
    assert session.inference_provider == "route-1"


@pytest.mark.parametrize("scripts", [[], [[assistant_error("overloaded")]]])
async def test_no_finished_exchange_answers_null_without_a_request(
    tmp_path: Path, scripts: list[Script]
) -> None:
    provider = FakeProvider(scripts)
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        if scripts:
            await client.prompt("Hi")
        response = await client.call("s", "suggest_prompt")

    assert response["success"] is True
    assert response["data"] == {"suggestion": None, "usage": None}
    assert len(provider.calls) == len(scripts)


async def test_stopped_turn_answers_null(tmp_path: Path) -> None:
    stopped = AssistantMessage(content="Half an ans", stop_reason="aborted")
    provider = FakeProvider([_reply("unused")])
    session = await _session(tmp_path, provider)
    session._harness.append_message(stopped)

    async with _serve(session) as client:
        response = await client.call("s", "suggest_prompt")

    assert response["data"] == {"suggestion": None, "usage": None}
    assert provider.calls == []


async def test_nothing_useful_answers_null_with_usage(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("Bye"), _reply("NONE", Usage(input=5, output=1))])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.prompt("Bye")
        response = await client.call("s", "suggest_prompt")

    assert response["data"]["suggestion"] is None  # type: ignore[index]
    assert response["data"]["usage"]["input"] == 5  # type: ignore[index]


async def test_tool_call_in_the_answer_never_runs(tmp_path: Path) -> None:
    call = ToolCall(id="c1", name="write", arguments={"path": "made.txt", "content": "x"})
    answer = AssistantMessage(content=[call], model="fake")
    provider = FakeProvider([_reply("Hi"), [tool_call_end(call), assistant_done(answer)]])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.prompt("Hello")
        response = await client.call("s", "suggest_prompt")

    assert response["data"]["suggestion"] is None  # type: ignore[index]
    assert not (tmp_path / "made.txt").exists()
    assert len(provider.calls) == 2


async def test_provider_error_is_an_error_response(tmp_path: Path) -> None:
    provider = FakeProvider([_reply("Hi"), [assistant_error("overloaded")]])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.prompt("Hello")
        response = await client.call("s", "suggest_prompt")

    assert response["success"] is False
    assert response["error"] == "Prompt suggestion failed: overloaded"


async def test_refused_while_streaming(tmp_path: Path) -> None:
    gate = anyio.Event()

    class SlowProvider(FakeProvider):
        def stream_response(self, **kwargs: object) -> AsyncIterator[AssistantMessageEvent]:
            source = super().stream_response(**kwargs)  # type: ignore[arg-type]

            async def iterator() -> AsyncIterator[AssistantMessageEvent]:
                await gate.wait()
                async for event in source:
                    yield event

            return iterator()

    provider = SlowProvider([_reply("Hi")])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.call("p", "prompt", message="Hello")
        response = await client.call("s", "suggest_prompt")
        gate.set()
        await _until(lambda: client.settled == 1)

    assert response["success"] is False
    assert response["error"] == "Cannot suggest a prompt while the agent is streaming"
    assert len(provider.calls) == 1


async def test_prompt_arriving_meanwhile_cancels_the_suggestion(tmp_path: Path) -> None:
    provider = HeldProvider([_reply("One"), _reply("never sent"), _reply("Two")])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.prompt("First")
        client.send("s", "suggest_prompt")
        await _until(lambda: provider.suggesting == 1)
        await client.prompt("Second")
        response = await client.response("s")

    assert response["success"] is True
    assert response["data"] == {"suggestion": None, "usage": None}
    assert provider.cancelled == 1
    assert [message.text for message in session.messages] == [  # type: ignore[union-attr]
        "First",
        "One",
        "Second",
        "Two",
    ]


async def test_other_commands_are_served_while_suggesting(tmp_path: Path) -> None:
    provider = HeldProvider([_reply("One"), _reply("Go on")])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.prompt("First")
        client.send("s", "suggest_prompt")
        await _until(lambda: provider.suggesting == 1)
        state = await client.call("state", "get_state")
        assert (await client.call("abort", "abort"))["success"] is True
        assert (await client.call("model", "set_model", modelId="other"))["success"] is True
        assert client.responses("s") == []
        provider.release.set()
        response = await client.response("s")

    assert state["data"]["isStreaming"] is False  # type: ignore[index]
    assert response["data"]["suggestion"] == "Go on"  # type: ignore[index]


async def test_replaced_session_cancels_the_suggestion(tmp_path: Path) -> None:
    provider = HeldProvider([_reply("One")])
    manager = SessionManager(TauPaths(home=tmp_path / ".tau", agents_home=tmp_path / ".agents"))
    record = manager.create_session(cwd=tmp_path, model="fake", title="First")
    other = manager.create_session(cwd=tmp_path, model="fake", title="Second")
    session = await _session(
        tmp_path,
        provider,
        storage=JsonlSessionStorage(record.path),
        session_id=record.id,
        session_manager=manager,
    )

    async with _serve(session) as client:
        await client.prompt("Hi")
        client.send("s", "suggest_prompt")
        await _until(lambda: provider.suggesting == 1)
        switched = await client.call("switch", "switch_session", sessionId=other.id)
        response = await client.response("s")

    assert switched["success"] is True
    assert session.session_id == other.id
    assert response["data"] == {"suggestion": None, "usage": None}
    assert provider.cancelled == 1


async def test_a_second_request_replaces_the_first(tmp_path: Path) -> None:
    provider = HeldProvider([_reply("One"), _reply("dropped"), _reply("Go on")])
    session = await _session(tmp_path, provider)

    async with _serve(session) as client:
        await client.prompt("First")
        client.send("s1", "suggest_prompt")
        await _until(lambda: provider.suggesting == 1)
        client.send("s2", "suggest_prompt")
        first = await client.response("s1")
        await _until(lambda: provider.suggesting == 2)
        provider.release.set()
        second = await client.response("s2")

    assert first["data"] == {"suggestion": None, "usage": None}
    assert second["data"]["suggestion"] == "Go on"  # type: ignore[index]


async def test_closing_stdin_does_not_wait_for_the_suggestion(tmp_path: Path) -> None:
    provider = HeldProvider([_reply("One")])
    session = await _session(tmp_path, provider)

    with anyio.fail_after(5):
        async with _serve(session) as client:
            await client.prompt("First")
            client.send("s", "suggest_prompt")
            await _until(lambda: provider.suggesting == 1)

    assert provider.cancelled == 1


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Run the tests", "Run the tests"),
        ('  "Run the   tests"  ', "Run the tests"),
        ("“Lance les tests”", "Lance les tests"),
        ("\n`Run the tests`\n\nThis follows from the fix.", "Run the tests"),
        ('Rename "foo" to "bar"', 'Rename "foo" to "bar"'),
        ('"foo" or "bar"', '"foo" or "bar"'),
        ("word " * 30, " ".join(["word"] * 16)),
        ("テ" * 100, "テ" * 80),
        ("none.", None),
        ('"NONE"', None),
        ("  \n ", None),
    ],
)
async def test_answer_is_cleaned_to_one_short_line(answer: str, expected: str | None) -> None:
    assert _sanitize_prompt_suggestion(answer) == expected
