"""Pi-compatible JSONL RPC frontend for a Tau coding session."""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Literal, Protocol, cast

import anyio
from pydantic import BaseModel

from tau_agent.messages import AssistantMessage, UserMessage
from tau_agent.session import JsonlSessionStorage
from tau_agent.session.entries import SessionEntry
from tau_agent.tools import AgentTool
from tau_agent.types import JSONValue
from tau_coding.commands import CommandRegistry
from tau_coding.events import CodingSessionEvent
from tau_coding.extensions.loader import ExtensionStatus
from tau_coding.extensions.runtime import ExtensionRuntime
from tau_coding.provider_config import (
    AnthropicProviderConfig,
    OpenAICompatibleProviderConfig,
    ProviderConfig,
    provider_thinking_levels,
)
from tau_coding.reload import CodingReloadSummary
from tau_coding.session import (
    CodingSession,
    ManualCompactionResult,
    ModelChoice,
    PromptSuggestion,
    TerminalCommandResult,
)
from tau_coding.session_manager import SessionManager
from tau_coding.session_stats import SessionStats

_MAX_RECORD_BYTES = 16 * 1024 * 1024


class RpcSession(Protocol):
    """Public CodingSession surface consumed by RPC mode."""

    @property
    def model(self) -> str: ...

    @property
    def provider_name(self) -> str: ...

    @property
    def thinking_level(self) -> str: ...

    @property
    def available_thinking_levels(self) -> tuple[str, ...]: ...

    @property
    def available_model_choices(self) -> tuple[ModelChoice, ...]: ...

    def provider_config(self, provider_name: str) -> ProviderConfig | None: ...

    def model_thinking(self, choice: ModelChoice) -> tuple[tuple[str, ...], str | None] | None: ...

    @property
    def messages(self) -> tuple[object, ...]: ...

    @property
    def session_id(self) -> str | None: ...

    @property
    def session_title(self) -> str | None: ...

    @property
    def session_manager(self) -> SessionManager | None: ...

    @property
    def storage(self) -> object: ...

    @property
    def auto_compact_token_threshold(self) -> int | None: ...

    @property
    def auto_compaction_enabled(self) -> bool: ...

    @property
    def context_window_tokens(self) -> int: ...

    @property
    def context_token_estimate(self) -> int: ...

    @property
    def queued_message_count(self) -> int: ...

    @property
    def session_stats(self) -> SessionStats: ...

    @property
    def command_registry(self) -> CommandRegistry: ...

    @property
    def extension_statuses(self) -> tuple[ExtensionStatus, ...]: ...

    @property
    def tools(self) -> tuple[AgentTool, ...]: ...

    @property
    def extension_tool_sources(self) -> dict[str, str]: ...

    @property
    def state(self) -> object: ...

    def prompt(
        self,
        content: str,
        *,
        streaming_behavior: Literal["steer", "follow_up"] | None = None,
        source: Literal["interactive", "extension"] = "interactive",
        custom_type: str | None = None,
        details: dict[str, JSONValue] | None = None,
    ) -> AsyncIterator[CodingSessionEvent]: ...

    def queue_follow_up_message(
        self,
        content: str,
        *,
        custom_type: str | None = None,
        details: dict[str, JSONValue] | None = None,
    ) -> None: ...

    def continue_queued(self) -> AsyncIterator[CodingSessionEvent] | None: ...

    @property
    def is_running(self) -> bool: ...

    def cancel(self) -> None: ...

    def set_model_choice(self, choice: ModelChoice) -> None: ...

    async def cycle_thinking_level(self) -> str: ...

    async def set_thinking_level(self, level: str) -> str: ...

    def set_auto_compaction_enabled(self, enabled: bool) -> None: ...

    async def compact_detailed(self, instructions: str | None = None) -> ManualCompactionResult: ...

    async def new_session(self) -> str: ...

    async def resume(self, session_id: str) -> str: ...

    async def session_entries(self) -> tuple[SessionEntry, ...]: ...

    async def tree_choices(self) -> tuple[object, ...]: ...

    async def branch_to_entry(self, entry_id: str) -> object: ...

    async def export(
        self, destination: Path | None = None, *, format: str | None = None
    ) -> Path: ...

    async def run_terminal_command(
        self, command: str, *, add_to_context: bool
    ) -> TerminalCommandResult: ...

    async def set_session_name(self, name: str) -> str: ...

    async def suggest_prompt(self) -> PromptSuggestion: ...

    async def set_extensions_enabled(self, changes: Mapping[str, bool]) -> CodingReloadSummary: ...

    async def emit_pending_session_start(self) -> None: ...

    async def aclose(self) -> None: ...


class RpcServer:
    """Read Pi-style commands and stream responses/events as strict JSONL."""

    def __init__(
        self,
        session: RpcSession,
        *,
        stdin: IO[str] | None = None,
        stdout: IO[str] | None = None,
    ) -> None:
        self._session = session
        self._stdin = stdin or sys.stdin
        self._stdout = stdout or sys.stdout
        self._write_lock = anyio.Lock()
        self._active_prompt_tasks = 0
        # Prompts between the command and their first event: the session is
        # not running yet, but an extension turn must not start beside them.
        self._prompts_starting = 0
        self._suggestion: anyio.CancelScope | None = None
        self._closing = False

    async def run(self) -> None:
        """Serve commands until stdin reaches EOF."""
        runtime = _extension_runtime(self._session)
        async with anyio.create_task_group() as tasks:
            if runtime is not None:
                # Extension events and extension-started turns may arrive at
                # any time, including between prompts.
                runtime.set_host_event_listener(self._write_extension_event)
                runtime.set_turn_requested_callback(
                    lambda content, custom_type, details: tasks.start_soon(
                        self._start_extension_turn, content, custom_type, details, tasks
                    )
                )
            await self._session.emit_pending_session_start()
            while True:
                line = await anyio.to_thread.run_sync(self._stdin.readline)
                if line == "":
                    break
                if line.endswith("\n"):
                    line = line[:-1]
                if line.endswith("\r"):
                    line = line[:-1]
                if not line:
                    continue
                if len(line.encode("utf-8")) > _MAX_RECORD_BYTES:
                    await self._error(None, "parse", "RPC record exceeds 16 MiB")
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    await self._error(None, "parse", f"Failed to parse command: {exc.msg}")
                    continue
                if not isinstance(value, dict):
                    await self._error(None, "parse", "Command must be a JSON object")
                    continue
                await self._dispatch(cast(dict[str, object], value), tasks)
            # The host is gone: start no more turns and write no more events.
            self._closing = True
            if runtime is not None:
                runtime.set_turn_requested_callback(None)
                runtime.set_host_event_listener(None)
            self._cancel_suggestion()
            if self._active_prompt_tasks:
                self._session.cancel()
        await self._session.aclose()

    async def _dispatch(self, command: dict[str, object], tasks: anyio.abc.TaskGroup) -> None:
        request_id = command.get("id")
        command_type = command.get("type")
        if not isinstance(command_type, str):
            await self._error(request_id, "parse", "Command requires a string 'type'")
            return
        try:
            if command_type in {"prompt", "steer", "follow_up"}:
                message = _required_string(command, "message")
                behavior: Literal["steer", "follow_up"] | None = None
                if command_type == "steer":
                    behavior = "steer"
                elif command_type == "follow_up":
                    behavior = "follow_up"
                explicit = command.get("streamingBehavior")
                if explicit is not None:
                    if explicit not in {"steer", "followUp"}:
                        raise ValueError("streamingBehavior must be 'steer' or 'followUp'")
                    behavior = "follow_up" if explicit == "followUp" else "steer"
                if self._active_prompt_tasks and behavior is None:
                    raise ValueError(
                        "Agent is already streaming; set streamingBehavior to steer or followUp"
                    )
                self._cancel_suggestion()
                stream = self._session.prompt(message, streaming_behavior=behavior)
                self._prompts_starting += 1
                try:
                    first_event = await anext(stream)
                except StopAsyncIteration:
                    await self._response(request_id, command_type)
                    return
                finally:
                    self._prompts_starting -= 1
                self._active_prompt_tasks += 1
                await self._response(request_id, command_type)
                tasks.start_soon(self._run_prompt, stream, first_event, tasks)
                return
            if command_type == "abort":
                self._session.cancel()
                await self._response(request_id, command_type)
                return
            if command_type == "get_state":
                await self._response(
                    request_id,
                    command_type,
                    {
                        "model": _model_wire(self._session),
                        "thinkingLevel": self._session.thinking_level,
                        "isStreaming": self._active_prompt_tasks > 0,
                        "isCompacting": False,
                        "steeringMode": "one-at-a-time",
                        "followUpMode": "one-at-a-time",
                        "sessionFile": _session_file(self._session),
                        "sessionId": self._session.session_id or "",
                        "sessionName": self._session.session_title,
                        "autoCompactionEnabled": self._session.auto_compaction_enabled,
                        "messageCount": len(self._session.messages),
                        "pendingMessageCount": self._session.queued_message_count,
                    },
                )
                return
            if command_type == "get_messages":
                await self._response(
                    request_id, command_type, {"messages": list(self._session.messages)}
                )
                return
            if command_type == "get_available_models":
                await self._response(
                    request_id,
                    command_type,
                    {
                        "models": [
                            _model_wire(self._session, choice=choice)
                            for choice in self._session.available_model_choices
                        ]
                    },
                )
                return
            if command_type == "set_model":
                provider = command.get("provider", self._session.provider_name)
                if not isinstance(provider, str):
                    raise ValueError("provider must be a string")
                self._session.set_model_choice(
                    ModelChoice(
                        provider_name=provider,
                        model=_required_string(command, "modelId"),
                    )
                )
                await self._response(request_id, command_type, _model_wire(self._session))
                return
            if command_type == "cycle_model":
                choices = self._session.available_model_choices
                if len(choices) <= 1:
                    await self._response(request_id, command_type, None, include_data=True)
                    return
                current = ModelChoice(
                    provider_name=self._session.provider_name,
                    model=self._session.model,
                )
                try:
                    index = choices.index(current)
                except ValueError:
                    index = -1
                choice = choices[(index + 1) % len(choices)]
                self._session.set_model_choice(choice)
                await self._response(
                    request_id,
                    command_type,
                    {
                        "model": _model_wire(self._session),
                        "thinkingLevel": self._session.thinking_level,
                        "isScoped": False,
                    },
                )
                return
            if command_type == "cycle_thinking_level":
                levels = self._session.available_thinking_levels
                if len(levels) <= 1:
                    await self._response(request_id, command_type, None, include_data=True)
                    return
                level = await self._session.cycle_thinking_level()
                await self._response(request_id, command_type, {"level": level})
                return
            if command_type == "get_available_thinking_levels":
                await self._response(
                    request_id,
                    command_type,
                    {"levels": list(self._session.available_thinking_levels)},
                )
                return
            if command_type == "set_thinking_level":
                await self._session.set_thinking_level(_required_string(command, "level"))
                await self._response(request_id, command_type)
                return
            if command_type == "compact":
                instructions = _optional_string(command, "customInstructions")
                result = await self._session.compact_detailed(instructions)
                await self._response(
                    request_id,
                    command_type,
                    {
                        "summary": result.summary,
                        "firstKeptEntryId": result.first_kept_entry_id,
                        "tokensBefore": result.tokens_before,
                        "estimatedTokensAfter": result.estimated_tokens_after,
                        "details": {},
                    },
                )
                return
            if command_type == "set_auto_compaction":
                self._session.set_auto_compaction_enabled(_required_bool(command, "enabled"))
                await self._response(request_id, command_type)
                return
            if command_type == "bash":
                bash_result = await self._session.run_terminal_command(
                    _required_string(command, "command"),
                    add_to_context=not bool(command.get("excludeFromContext", False)),
                )
                await self._response(
                    request_id,
                    command_type,
                    {
                        "output": bash_result.output,
                        "exitCode": bash_result.exit_code,
                        "cancelled": False,
                        "truncated": False,
                    },
                )
                return
            if command_type == "abort_bash":
                raise ValueError("abort_bash is not supported by Tau yet")
            if command_type == "new_session":
                self._cancel_suggestion()
                await self._session.new_session()
                await self._response(request_id, command_type, {"cancelled": False})
                return
            if command_type == "switch_session":
                session_ref = command.get("sessionId", command.get("sessionPath"))
                if not isinstance(session_ref, str):
                    raise ValueError("switch_session requires sessionPath")
                session_id = _resolve_session_id(self._session, session_ref)
                self._cancel_suggestion()
                await self._session.resume(session_id)
                await self._response(request_id, command_type, {"cancelled": False})
                return
            if command_type == "get_session_stats":
                await self._response(
                    request_id,
                    command_type,
                    _session_stats_wire(self._session),
                )
                return
            if command_type == "export_html":
                output_path = _optional_string(command, "outputPath")
                path = await self._session.export(
                    Path(output_path).expanduser() if output_path is not None else None,
                    format="html",
                )
                await self._response(request_id, command_type, {"path": str(path)})
                return
            if command_type == "get_fork_messages":
                entries = await self._session.session_entries()
                await self._response(
                    request_id,
                    command_type,
                    {
                        "messages": [
                            {"entryId": entry.id, "text": entry.message.text}
                            for entry in entries
                            if entry.type == "message" and isinstance(entry.message, UserMessage)
                        ]
                    },
                )
                return
            if command_type == "get_entries":
                cursor_entries = list(await self._session.session_entries())
                since = _optional_string(command, "since")
                if since is not None:
                    try:
                        index = next(
                            i for i, entry in enumerate(cursor_entries) if entry.id == since
                        )
                    except StopIteration as exc:
                        raise ValueError(f"Entry not found: {since}") from exc
                    cursor_entries = cursor_entries[index + 1 :]
                await self._response(
                    request_id,
                    command_type,
                    {
                        "entries": [
                            projected
                            for entry in cursor_entries
                            if (projected := _entry_wire(entry, self._session.provider_name))
                            is not None
                        ],
                        "leafId": _leaf_id(self._session.state),
                    },
                )
                return
            if command_type == "get_tree":
                entries = await self._session.session_entries()
                await self._response(
                    request_id,
                    command_type,
                    {
                        "tree": _tree_wire(entries, self._session.provider_name),
                        "leafId": _leaf_id(self._session.state),
                    },
                )
                return
            if command_type == "get_last_assistant_text":
                text = next(
                    (
                        message.text
                        for message in reversed(self._session.messages)
                        if isinstance(message, AssistantMessage)
                    ),
                    None,
                )
                await self._response(request_id, command_type, {"text": text})
                return
            if command_type == "set_session_name":
                await self._session.set_session_name(_required_string(command, "name"))
                await self._response(request_id, command_type)
                return
            if command_type == "suggest_prompt":
                if self._active_prompt_tasks or self._prompts_starting or self._session.is_running:
                    raise ValueError("Cannot suggest a prompt while the agent is streaming")
                self._cancel_suggestion()
                self._suggestion = anyio.CancelScope()
                tasks.start_soon(self._suggest_prompt, request_id, self._suggestion)
                return
            if command_type == "fork":
                entry_id = _required_string(command, "entryId")
                entries = await self._session.session_entries()
                selected_text = next(
                    (
                        entry.message.text
                        for entry in entries
                        if entry.id == entry_id
                        and entry.type == "message"
                        and isinstance(entry.message, UserMessage)
                    ),
                    "",
                )
                self._cancel_suggestion()
                await self._session.branch_to_entry(entry_id)
                await self._response(
                    request_id,
                    command_type,
                    {"text": selected_text, "cancelled": False},
                )
                return
            if command_type == "get_extensions":
                await self._response(
                    request_id, command_type, {"extensions": _extensions_wire(self._session)}
                )
                return
            if command_type == "get_tools":
                await self._response(
                    request_id, command_type, {"tools": _tools_wire(self._session)}
                )
                return
            if command_type == "set_extension_enabled":
                name = _required_string(command, "name")
                enabled = _required_bool(command, "enabled")
                if self._active_prompt_tasks:
                    raise ValueError("Cannot change extensions while the agent is streaming")
                await self._session.set_extensions_enabled({name: enabled})
                await self._response(
                    request_id, command_type, {"extensions": _extensions_wire(self._session)}
                )
                return
            if command_type == "get_commands":
                commands = self._session.command_registry.list_commands()
                await self._response(
                    request_id,
                    command_type,
                    {
                        "commands": [
                            {
                                "name": item.name,
                                "description": item.description,
                                "source": "extension",
                                "sourceInfo": {
                                    "path": "tau://command/" + item.name,
                                    "source": "tau",
                                    "scope": "temporary",
                                    "origin": "top-level",
                                },
                            }
                            for item in commands
                        ]
                    },
                )
                return
            extension_command = (
                runtime.rpc_command(command_type)
                if (runtime := _extension_runtime(self._session)) is not None
                else None
            )
            if extension_command is not None:
                params = {
                    key: cast(JSONValue, value)
                    for key, value in command.items()
                    if key not in {"type", "id"}
                }
                extension_result = await extension_command.handler(params)
                await self._response(request_id, command_type, extension_result, include_data=True)
                return
            raise ValueError(f"Unknown command: {command_type}")
        except Exception as exc:
            await self._error(request_id, command_type, str(exc))

    def _cancel_suggestion(self) -> None:
        if self._suggestion is not None:
            self._suggestion.cancel()
            self._suggestion = None

    async def _suggest_prompt(self, request_id: object, scope: anyio.CancelScope) -> None:
        """Answer one `suggest_prompt` beside the command loop; null when cancelled."""
        suggestion = PromptSuggestion()
        error: str | None = None
        try:
            with scope:
                suggestion = await self._session.suggest_prompt()
        except Exception as exc:
            error = str(exc)
        if self._suggestion is scope:
            self._suggestion = None
        if error is not None and not scope.cancel_called:
            await self._error(request_id, "suggest_prompt", error)
            return
        await self._response(
            request_id,
            "suggest_prompt",
            {"suggestion": suggestion.text, "usage": suggestion.usage},
        )

    def _write_extension_event(
        self, extension: str, event: str, data: dict[str, JSONValue]
    ) -> None:
        """Write an extension event immediately, between or during prompts."""
        payload = json.dumps(
            _jsonable(
                {"type": "extension_event", "extension": extension, "event": event, "data": data}
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        # A synchronous write cannot interleave with `_write`, whose locked
        # section never yields between writing and flushing a record.
        self._stdout.write(payload + "\n")
        self._stdout.flush()

    async def _start_extension_turn(
        self,
        content: str,
        custom_type: str | None,
        details: dict[str, JSONValue] | None,
        tasks: anyio.abc.TaskGroup,
    ) -> None:
        """Run a message an extension delivered while the session was idle."""
        if self._closing:
            return
        if self._active_prompt_tasks or self._prompts_starting or self._session.is_running:
            # A run started meanwhile; let it (or the drain after it) read it.
            self._session.queue_follow_up_message(content, custom_type=custom_type, details=details)
            return
        self._cancel_suggestion()
        self._active_prompt_tasks += 1
        started = False
        try:
            stream = self._session.prompt(
                content, source="extension", custom_type=custom_type, details=details
            )
            try:
                first_event = await anext(stream)
            except StopAsyncIteration:
                return
            started = True
            tasks.start_soon(self._run_prompt, stream, first_event, tasks)
        except RuntimeError:
            # Lost a race with another run: queue it for that run instead.
            self._session.queue_follow_up_message(content, custom_type=custom_type, details=details)
        except ValueError as exc:
            await self._write({"type": "rpc_error", "error": str(exc)})
        finally:
            if not started:
                self._active_prompt_tasks -= 1

    async def _drain_queued(self, tasks: anyio.abc.TaskGroup) -> None:
        """Run messages queued too late for the run that just ended."""
        if self._closing or self._active_prompt_tasks or self._prompts_starting:
            return
        stream = self._session.continue_queued()
        if stream is None:
            return
        self._cancel_suggestion()
        self._active_prompt_tasks += 1
        started = False
        try:
            first_event = await anext(stream)
            started = True
            tasks.start_soon(self._run_prompt, stream, first_event, tasks)
        except StopAsyncIteration:
            pass
        except (RuntimeError, ValueError) as exc:
            await self._write({"type": "rpc_error", "error": str(exc)})
        finally:
            if not started:
                self._active_prompt_tasks -= 1

    async def _run_prompt(
        self,
        stream: AsyncIterator[CodingSessionEvent],
        first_event: CodingSessionEvent,
        tasks: anyio.abc.TaskGroup,
    ) -> None:
        try:
            await self._write(first_event)
            async for event in stream:
                await self._write(event)
        except (RuntimeError, ValueError) as exc:
            await self._write({"type": "rpc_error", "error": str(exc)})
        finally:
            self._active_prompt_tasks -= 1
            if not self._active_prompt_tasks and not self._closing:
                tasks.start_soon(self._drain_queued, tasks)

    async def _response(
        self,
        request_id: object,
        command: str,
        data: object | None = None,
        *,
        include_data: bool = False,
    ) -> None:
        response: dict[str, object] = {
            "type": "response",
            "command": command,
            "success": True,
        }
        if request_id is not None:
            response["id"] = request_id
        if data is not None or include_data:
            response["data"] = data
        await self._write(response)

    async def _error(self, request_id: object, command: str, error: str) -> None:
        response: dict[str, object] = {
            "type": "response",
            "command": command,
            "success": False,
            "error": error,
        }
        if request_id is not None:
            response["id"] = request_id
        await self._write(response)

    async def _write(self, value: object) -> None:
        payload = json.dumps(_jsonable(value), ensure_ascii=False, separators=(",", ":"))
        async with self._write_lock:
            self._stdout.write(payload + "\n")
            self._stdout.flush()


def _required_string(command: Mapping[str, object], key: str) -> str:
    value = command.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _required_bool(command: Mapping[str, object], key: str) -> bool:
    value = command.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _optional_string(command: Mapping[str, object], key: str) -> str | None:
    value = command.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _leaf_id(state: object) -> object:
    return getattr(state, "active_leaf_id", None)


def _model_wire(session: RpcSession, *, choice: ModelChoice | None = None) -> dict[str, JSONValue]:
    selected = choice or ModelChoice(provider_name=session.provider_name, model=session.model)
    provider = session.provider_config(selected.provider_name)
    metadata = provider.model_metadata.get(selected.model) if provider is not None else None
    configured_api = (
        provider.api
        if isinstance(provider, OpenAICompatibleProviderConfig | AnthropicProviderConfig)
        else None
    )
    api = (
        metadata.api
        if metadata is not None and metadata.api is not None
        else configured_api
        if isinstance(configured_api, str)
        else "openai-responses"
        if selected.provider_name == "openai-codex"
        else "openai-completions"
    )
    reasoning = (
        metadata.reasoning
        if metadata is not None and metadata.reasoning is not None
        else bool(provider_thinking_levels(provider, model=selected.model))
        if provider is not None
        else bool(session.available_thinking_levels)
    )
    context_window = (
        metadata.context_window
        if metadata is not None and metadata.context_window is not None
        else provider.context_windows.get(selected.model)
        if provider is not None
        else None
    )
    cost = metadata.cost if metadata is not None else {}
    thinking = session.model_thinking(selected)
    return {
        "id": selected.model,
        "name": metadata.name if metadata is not None and metadata.name else selected.model,
        "api": api,
        "provider": selected.provider_name,
        "baseUrl": (
            metadata.base_url
            if metadata is not None and metadata.base_url is not None
            else provider.base_url
            if provider is not None
            else ""
        ),
        "reasoning": reasoning,
        "input": list(metadata.input) if metadata is not None and metadata.input else ["text"],
        "contextWindow": context_window or session.context_window_tokens,
        "maxTokens": (
            metadata.max_tokens
            if metadata is not None and metadata.max_tokens is not None
            else 16_384
        ),
        "cost": {
            "input": cost.get("input", 0.0),
            "output": cost.get("output", 0.0),
            "cacheRead": cost.get("cacheRead", 0.0),
            "cacheWrite": cost.get("cacheWrite", 0.0),
        },
        # Tau's own fields: the levels Tau offers for this model (null: unknown), and
        # the level a session started on it uses (null: none, or picked when it runs).
        "thinkingLevels": list(thinking[0]) if thinking is not None else None,
        "thinkingDefault": thinking[1] if thinking is not None else None,
    }


def _extensions_wire(session: RpcSession) -> list[dict[str, object]]:
    return [
        {
            "name": status.name,
            "source": status.source,
            "path": str(status.path) if status.path is not None else None,
            "state": status.state,
        }
        for status in session.extension_statuses
    ]


def _tools_wire(session: RpcSession) -> list[dict[str, object]]:
    # The visible tools in the order the model sees them. The extension runtime
    # records which extension registered each tool (an override of a built-in
    # name included); every other tool is one of Tau's own.
    sources = session.extension_tool_sources
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "source": "extension" if tool.name in sources else "builtin",
            "extension": sources.get(tool.name),
        }
        for tool in session.tools
    ]


def _session_file(session: RpcSession) -> str | None:
    storage = session.storage
    return str(storage.path) if isinstance(storage, JsonlSessionStorage) else None


def _session_stats_wire(session: RpcSession) -> dict[str, JSONValue]:
    stats = session.session_stats
    user_messages = sum(isinstance(message, UserMessage) for message in session.messages)
    assistant_messages = sum(isinstance(message, AssistantMessage) for message in session.messages)
    uncached_input = max(
        0,
        stats.input_tokens - stats.cached_input_tokens - stats.cache_write_tokens,
    )
    return {
        "sessionFile": _session_file(session),
        "sessionId": session.session_id or "",
        "userMessages": user_messages,
        "assistantMessages": assistant_messages,
        "toolCalls": stats.tool_call_count,
        "toolResults": stats.tool_call_count,
        "totalMessages": len(session.messages),
        "tokens": {
            "input": uncached_input,
            "output": stats.output_tokens,
            "cacheRead": stats.cached_input_tokens,
            "cacheWrite": stats.cache_write_tokens,
            "total": (
                uncached_input
                + stats.output_tokens
                + stats.cached_input_tokens
                + stats.cache_write_tokens
            ),
        },
        "cost": stats.estimated_cost if stats.estimated_cost is not None else 0.0,
        "contextUsage": {
            "tokens": session.context_token_estimate,
            "contextWindow": session.context_window_tokens,
            "percent": round(
                session.context_token_estimate / session.context_window_tokens * 100,
                2,
            ),
        },
    }


def _entry_wire(entry: SessionEntry, provider_name: str) -> dict[str, JSONValue] | None:
    if entry.type == "leaf":
        return None
    timestamp = datetime.fromtimestamp(entry.timestamp, tz=UTC)
    base: dict[str, JSONValue] = {
        "type": entry.type,
        "id": entry.id,
        "parentId": entry.parent_id,
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
    }
    if entry.type == "message":
        return {**base, "message": _jsonable(entry.message)}
    if entry.type == "custom_message":
        return {
            **base,
            "customType": entry.custom_type,
            "content": _jsonable(entry.content),
            "details": entry.details,
            "display": entry.display,
        }
    if entry.type == "model_change":
        return {
            **base,
            "provider": entry.provider or provider_name,
            "modelId": entry.model,
        }
    if entry.type == "thinking_level_change":
        return {**base, "thinkingLevel": entry.thinking_level or "off"}
    if entry.type == "compaction":
        if entry.first_kept_entry_id is None or entry.tokens_before is None:
            return {
                **base,
                "type": "custom",
                "customType": "tau.compaction",
                "data": {
                    "summary": entry.summary,
                    **({"usage": _jsonable(entry.usage)} if entry.usage is not None else {}),
                },
            }
        return {
            **base,
            "summary": entry.summary,
            "firstKeptEntryId": entry.first_kept_entry_id,
            "tokensBefore": entry.tokens_before,
            **({"usage": _jsonable(entry.usage)} if entry.usage is not None else {}),
            "details": {},
        }
    if entry.type == "branch_summary":
        return {
            **base,
            "fromId": entry.branch_root_id or entry.parent_id or entry.id,
            "summary": entry.summary,
            **({"usage": _jsonable(entry.usage)} if entry.usage is not None else {}),
            "details": {},
        }
    if entry.type == "custom":
        return {**base, "customType": entry.namespace, "data": entry.data}
    if entry.type == "label":
        return {**base, "targetId": entry.target_id, "label": entry.label}
    if entry.type == "session_info":
        return {**base, "name": entry.title}
    raise AssertionError(f"Unhandled Tau session entry: {entry.type}")


def _tree_wire(entries: tuple[SessionEntry, ...], provider_name: str) -> list[JSONValue]:
    visible = tuple(entry for entry in entries if entry.type != "leaf")
    children: dict[str | None, list[SessionEntry]] = {}
    ids = {entry.id for entry in visible}
    for entry in visible:
        parent = entry.parent_id if entry.parent_id in ids else None
        children.setdefault(parent, []).append(entry)

    def build(entry: SessionEntry) -> dict[str, JSONValue]:
        projected = _entry_wire(entry, provider_name)
        if projected is None:
            raise AssertionError("Leaf entries must be filtered before tree projection")
        return {
            "entry": projected,
            "children": [build(child) for child in children.get(entry.id, [])],
        }

    return [build(entry) for entry in children.get(None, [])]


def _resolve_session_id(session: RpcSession, reference: str) -> str:
    manager = session.session_manager
    if manager is None:
        raise ValueError("Session manager is not available")
    direct = manager.get_session(reference)
    if direct is not None:
        return direct.id
    candidate = Path(reference).expanduser().resolve(strict=False)
    for record in manager.list_sessions():
        if record.path.resolve(strict=False) == candidate:
            return record.id
    raise ValueError(f"Unknown session: {reference}")


def _extension_runtime(session: object) -> ExtensionRuntime | None:
    runtime = getattr(session, "extension_runtime", None)
    return runtime if isinstance(runtime, ExtensionRuntime) else None


def _jsonable(value: object) -> JSONValue:
    if isinstance(value, BaseModel):
        return cast(JSONValue, value.model_dump(mode="json", by_alias=True))
    if is_dataclass(value) and not isinstance(value, type):
        return cast(JSONValue, asdict(value))
    if isinstance(value, Mapping):
        return cast(
            JSONValue,
            {str(key): _jsonable(item) for key, item in value.items()},
        )
    if isinstance(value, (list, tuple)):
        return cast(JSONValue, [_jsonable(item) for item in value])
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "model_dump"):
        return cast(JSONValue, value.model_dump(mode="json", by_alias=True))
    return str(value)


async def run_rpc_session(session: CodingSession) -> None:
    """Run RPC mode for an already configured CodingSession."""
    await RpcServer(session).run()
