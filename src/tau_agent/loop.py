"""Pure Pi-compatible provider/tool agent loop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from inspect import isawaitable
from time import monotonic_ns

from tau_agent.events import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from tau_agent.messages import (
    AgentMessage,
    AssistantMessage,
    ResponseTiming,
    TextContent,
    ToolCall,
    ToolResultMessage,
)
from tau_agent.provider import CancellationToken, ModelProvider
from tau_agent.provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantStartEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from tau_agent.tool_history import repair_tool_history
from tau_agent.tools import AgentTool, AgentToolResult
from tau_agent.turns import AgentTurnContext, AgentTurnDecision, FinishTurn

BeforeToolCall = Callable[[ToolCall], Awaitable[tuple[bool, str | None]]]
AfterToolCall = Callable[
    [ToolCall, AgentToolResult, bool],
    Awaitable[tuple[AgentToolResult, bool]],
]
TransformContext = Callable[
    [list[AgentMessage], CancellationToken | None],
    Awaitable[list[AgentMessage]] | list[AgentMessage],
]


async def run_agent_loop(
    *,
    provider: ModelProvider,
    model: str,
    system: str,
    messages: list[AgentMessage],
    tools: list[AgentTool],
    prompts: Sequence[AgentMessage] = (),
    prelude_messages: Sequence[AgentMessage] = (),
    max_turns: int | None = None,
    signal: CancellationToken | None = None,
    session_id: str | None = None,
    get_steering_messages: Callable[[], Sequence[AgentMessage]] | None = None,
    get_follow_up_messages: Callable[[], Sequence[AgentMessage]] | None = None,
    before_tool_call: BeforeToolCall | None = None,
    after_tool_call: AfterToolCall | None = None,
    finish_turn: FinishTurn | None = None,
    transform_context: TransformContext | None = None,
) -> AsyncIterator[AgentEvent]:
    """Run the provider/tool loop and emit Pi-compatible agent events.

    Args:
        transform_context: Optional session-owned hook applied to the request
            payload before every provider call. It receives a fresh copy of the
            replayable context (never the loop's durable history) plus the
            active cancellation token, and returns the replacement payload. A
            returned awaitable is awaited. The hook may compact, reorder, or
            annotate the request context, but mutating the input list has no
            effect on durable history: the loop always continues from its own
            message list. Exceptions from the hook propagate to the caller —
            hooks that must not lose a turn (for example best-effort
            compaction) are expected to catch their own failures and return
            the original context.
    """
    new_messages = list(prompts)
    if prompts:
        messages.extend(prompts)

    yield AgentStartEvent()
    yield TurnStartEvent()
    for message in prelude_messages:
        yield MessageStartEvent(message=message)
        yield MessageEndEvent(message=message)
    for prompt in prompts:
        yield MessageStartEvent(message=prompt)
        yield MessageEndEvent(message=prompt)

    if max_turns is not None and max_turns < 1:
        error = _error_message(model, "max_turns must be at least 1")
        messages.append(error)
        new_messages.append(error)
        yield MessageStartEvent(message=error)
        yield MessageEndEvent(message=error)
        await _finish_turn(finish_turn, error, (), messages, new_messages, signal)
        yield TurnEndEvent(message=error)
        yield AgentEndEvent(messages=new_messages)
        return

    tool_by_name = {tool.name: tool for tool in tools}
    turn = 1
    first_turn = True
    pending = tuple(get_steering_messages() if get_steering_messages else ())
    # Error text of the tool call that cancelled the run, e.g. a hook's reason.
    stop_note: str | None = None
    explicit_continuation = False

    while True:
        has_more_tools = True
        while has_more_tools or pending:
            if not first_turn:
                yield TurnStartEvent()
            first_turn = False

            for message in pending:
                messages.append(message)
                new_messages.append(message)
                yield MessageStartEvent(message=message)
                yield MessageEndEvent(message=message)
            pending = ()

            if max_turns is not None and turn > max_turns:
                error = _error_message(model, f"Agent stopped after max_turns={max_turns}")
                messages.append(error)
                new_messages.append(error)
                yield MessageStartEvent(message=error)
                yield MessageEndEvent(message=error)
                await _finish_turn(finish_turn, error, (), messages, new_messages, signal)
                yield TurnEndEvent(message=error)
                yield AgentEndEvent(messages=new_messages)
                return

            if signal is not None and signal.is_cancelled():
                # A request started after a cancel would fail as a provider error.
                aborted = _aborted_message(model, stop_note)
                messages.append(aborted)
                new_messages.append(aborted)
                yield MessageStartEvent(message=aborted)
                yield MessageEndEvent(message=aborted)
                await _finish_turn(finish_turn, aborted, (), messages, new_messages, signal)
                yield TurnEndEvent(message=aborted)
                yield AgentEndEvent(messages=new_messages)
                return

            # Python async generators cannot pass a yielding callback through a
            # normal await cleanly, so consume the assistant sub-generator and
            # retain its final message through the terminal event.
            assistant = None
            request_messages = await _apply_transform_context(
                transform_context, _provider_context(messages), signal
            )
            async for event in _assistant_events(
                provider=provider,
                model=model,
                system=system,
                messages=request_messages,
                tools=tools,
                signal=signal,
                session_id=session_id,
            ):
                if isinstance(event, MessageEndEvent) and isinstance(
                    event.message, AssistantMessage
                ):
                    # Subscribers persist at message_end. The consumer may close
                    # the stream there, so commit before yielding the event.
                    assistant = event.message
                    messages.append(assistant)
                    new_messages.append(assistant)
                yield event

            if assistant is None:  # defensive: _assistant_events always terminates
                assistant = _error_message(model, "Provider produced no assistant message")
                yield MessageStartEvent(message=assistant)
                messages.append(assistant)
                new_messages.append(assistant)
                yield MessageEndEvent(message=assistant)

            if assistant.stop_reason in {"error", "aborted"}:
                await _finish_turn(finish_turn, assistant, (), messages, new_messages, signal)
                yield TurnEndEvent(message=assistant)
                yield AgentEndEvent(messages=new_messages)
                return

            tool_results: list[ToolResultMessage] = []
            calls = list(assistant.tool_calls)
            all_tools_terminate = True
            for call in calls:
                cancelled_before = signal is not None and signal.is_cancelled()
                async for event in _execute_tool_call(
                    call,
                    tool_by_name,
                    signal,
                    before_tool_call,
                    after_tool_call,
                ):
                    if isinstance(event, ToolExecutionEndEvent):
                        all_tools_terminate = all_tools_terminate and event.result.terminate is True
                    if isinstance(event, MessageEndEvent) and isinstance(
                        event.message, ToolResultMessage
                    ):
                        tool_results.append(event.message)
                        messages.append(event.message)
                        new_messages.append(event.message)
                        if (
                            stop_note is None
                            and not cancelled_before
                            and signal is not None
                            and signal.is_cancelled()
                            and event.message.is_error
                        ):
                            stop_note = event.message.text or None
                    yield event

            # Termination is a batch scheduling hint, not an interruption of
            # sibling tools or cancellation. Only final, post-hook results count.
            has_more_tools = bool(calls) and (
                not all_tools_terminate or (signal is not None and signal.is_cancelled())
            )
            decision = await _finish_turn(
                finish_turn, assistant, tool_results, messages, new_messages, signal
            )
            yield TurnEndEvent(message=assistant, tool_results=tool_results)
            if decision is not None and decision.action == "end":
                yield AgentEndEvent(messages=new_messages)
                return

            turn += 1
            explicit_continuation = decision is not None and decision.action == "continue"
            pending = tuple(get_steering_messages() if get_steering_messages else ())
            if has_more_tools or pending:
                explicit_continuation = False

        follow_ups = tuple(get_follow_up_messages() if get_follow_up_messages else ())
        if follow_ups:
            pending = follow_ups
            explicit_continuation = False
            continue
        if explicit_continuation:
            explicit_continuation = False
            continue
        break

    yield AgentEndEvent(messages=new_messages)


async def _finish_turn(
    callback: FinishTurn | None,
    message: AssistantMessage,
    tool_results: Sequence[ToolResultMessage],
    messages: Sequence[AgentMessage],
    new_messages: Sequence[AgentMessage],
    signal: CancellationToken | None,
) -> AgentTurnDecision | None:
    if callback is None:
        return None
    decision = callback(
        AgentTurnContext(
            message=message,
            tool_results=tuple(tool_results),
            messages=tuple(messages),
            new_messages=tuple(new_messages),
        ),
        signal,
    )
    return await decision if isawaitable(decision) else decision


def _provider_context(messages: list[AgentMessage]) -> list[AgentMessage]:
    """Return replayable messages while retaining failures in durable history.

    Providers cannot consistently accept an assistant turn with no content. Tau
    persists terminal failures for diagnostics, but an empty failed or aborted
    turn is not model context and must not poison the next request.
    """
    replayable = tuple(
        message
        for message in messages
        if not (
            isinstance(message, AssistantMessage)
            and message.stop_reason in {"error", "aborted"}
            and not message.content
        )
    )
    return list(repair_tool_history(replayable).messages)


async def _apply_transform_context(
    transform_context: TransformContext | None,
    request_messages: list[AgentMessage],
    signal: CancellationToken | None,
) -> list[AgentMessage]:
    """Apply the optional session transform to one request payload.

    The hook always receives a fresh copy, so in-place mutation of its input
    cannot reach durable loop history. Both plain and awaitable returns are
    accepted, mirroring the harness's other session-owned hooks.
    """
    if transform_context is None:
        return request_messages
    transformed = transform_context(list(request_messages), signal)
    if isawaitable(transformed):
        return list(await transformed)
    return list(transformed)


async def _assistant_events(
    *,
    provider: ModelProvider,
    model: str,
    system: str,
    messages: list[AgentMessage],
    tools: list[AgentTool],
    signal: CancellationToken | None,
    session_id: str | None,
) -> AsyncIterator[AgentEvent]:
    source: AsyncIterator[AssistantMessageEvent] = provider.stream_response(
        model=model,
        system=system,
        messages=messages,
        tools=tools,
        signal=signal,
        session_id=session_id,
    )
    started = False
    provider_elapsed_ns = 0
    first_output_elapsed_ns: int | None = None
    source_iterator = source.__aiter__()
    while True:
        wait_started_ns = monotonic_ns()
        try:
            event = await anext(source_iterator)
        except StopAsyncIteration:
            break
        provider_elapsed_ns += max(0, monotonic_ns() - wait_started_ns)
        if first_output_elapsed_ns is None and isinstance(
            event,
            (
                TextDeltaEvent,
                ThinkingDeltaEvent,
                ToolCallStartEvent,
                ToolCallDeltaEvent,
                ToolCallEndEvent,
            ),
        ):
            first_output_elapsed_ns = provider_elapsed_ns
        if isinstance(event, AssistantStartEvent):
            started = True
            yield MessageStartEvent(message=event.partial)
        elif isinstance(event, AssistantDoneEvent):
            event.message.timing = _response_timing(
                first_output_elapsed_ns,
                provider_elapsed_ns,
            )
            if not started:
                yield MessageStartEvent(message=event.message)
            yield MessageEndEvent(message=event.message)
        elif isinstance(event, AssistantErrorEvent):
            event.error.timing = _response_timing(
                first_output_elapsed_ns,
                provider_elapsed_ns,
            )
            if not started:
                yield MessageStartEvent(message=event.error)
            yield MessageEndEvent(message=event.error)
        else:
            yield MessageUpdateEvent(
                message=event.partial,
                assistant_message_event=event,
            )


def _response_timing(
    first_output_elapsed_ns: int | None,
    total_elapsed_ns: int,
) -> ResponseTiming:
    """Build persistable durations from time spent awaiting provider events."""
    return ResponseTiming(
        time_to_first_output_ms=(
            first_output_elapsed_ns // 1_000_000 if first_output_elapsed_ns is not None else None
        ),
        total_duration_ms=total_elapsed_ns // 1_000_000,
    )


async def _execute_tool_call(
    call: ToolCall,
    tools: Mapping[str, AgentTool],
    signal: CancellationToken | None,
    before_tool_call: BeforeToolCall | None,
    after_tool_call: AfterToolCall | None,
) -> AsyncIterator[AgentEvent]:
    yield ToolExecutionStartEvent(
        tool_call_id=call.id,
        tool_name=call.name,
        args=call.arguments,
    )

    blocked = False
    block_reason: str | None = None
    if before_tool_call is not None:
        blocked, block_reason = await before_tool_call(call)

    if blocked:
        result = _error_result(block_reason or "Tool execution was blocked")
    elif signal is not None and signal.is_cancelled():
        result = _error_result("Operation aborted")
    else:
        tool = tools.get(call.name)
        if tool is None:
            result = _error_result(f"Tool {call.name} not found")
        else:
            result, updates = await _run_tool(tool, call, signal)
            for update in updates:
                yield ToolExecutionUpdateEvent(
                    tool_call_id=call.id,
                    tool_name=call.name,
                    args=call.arguments,
                    partial_result=update,
                )

    is_error = result.is_error
    if after_tool_call is not None:
        result, is_error = await after_tool_call(call, result, is_error)

    yield ToolExecutionEndEvent(
        tool_call_id=call.id,
        tool_name=call.name,
        result=result,
        is_error=is_error,
    )
    message = ToolResultMessage(
        tool_call_id=call.id,
        tool_name=call.name,
        content=result.content,
        details=result.details,
        added_tool_names=result.added_tool_names,
        is_error=is_error,
    )
    yield MessageStartEvent(message=message)
    yield MessageEndEvent(message=message)


async def _run_tool(
    tool: AgentTool,
    call: ToolCall,
    signal: CancellationToken | None,
) -> tuple[AgentToolResult, list[AgentToolResult]]:
    updates: list[AgentToolResult] = []
    accepting = True

    def on_update(partial: AgentToolResult) -> None:
        if accepting:
            updates.append(partial.model_copy(deep=True))

    try:
        result = await tool.execute(call.id, call.arguments, signal, on_update)
        return result, updates
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - tools are an isolation boundary
        return _error_result(str(exc)), updates
    finally:
        accepting = False


def _error_result(message: str) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=message)], details={}, is_error=True)


def _error_message(model: str, message: str) -> AssistantMessage:
    return AssistantMessage(
        model=model,
        content=[],
        stop_reason="error",
        error_message=message,
    )


def _aborted_message(model: str, reason: str | None) -> AssistantMessage:
    return AssistantMessage(
        model=model,
        content=[],
        stop_reason="aborted",
        error_message=reason or "Operation aborted",
    )
