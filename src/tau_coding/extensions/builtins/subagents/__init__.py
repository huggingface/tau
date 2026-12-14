"""Built-in subagents extension.

Gives the model an ``agent`` tool that hands a task to a fresh child coding
session (a *subagent*), in the foreground (the tool call waits for the answer)
or in the background (the tool returns at once and a ``<task-notification>``
starts a new turn when the subagent finishes). ``get_subagent_result`` and
``steer_subagent`` complete the set.

Design notes (see ``dev-notes/subagents.md``):

* Each subagent is a ``CodingSession`` built through the child-session seam:
  the parent's provider, model, thinking level and project trust, its own
  transcript, and this extension loaded again so it can nest.
* All subagents started under one main session form a *tree* that shares the
  settings, a concurrency limit and the host event channel. Depth counts
  levels below the main agent; at the deepest level the tools are hidden.
* Transcripts persist next to the main session file, under
  ``<session>.subagents/<id>.jsonl`` with an ``<id>.json`` summary, so hosts
  can show a subagent's conversation after the process exits.
* Headless hosts get ``subagent_start`` / ``subagent_update`` /
  ``subagent_end`` / ``subagent_event`` extension events and the
  ``get_subagents``, ``get_subagent_messages``, ``steer_subagent``,
  ``stop_subagent`` and ``set_subagents`` RPC commands.
* The ``<task-notification>`` is a custom message: the model reads the XML,
  while frontends show it through a message renderer (``render_notification``).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast
from uuid import uuid4

from rich.markup import escape

from tau_agent.messages import AgentMessage, AssistantMessage, ImageContent, TextContent
from tau_agent.session.entries import SessionEntry
from tau_agent.tools import AgentTool, AgentToolResult, ToolCancellationToken, ToolUpdateCallback
from tau_agent.types import JSONValue
from tau_coding.built_in_extensions import BuiltInExtensionContext
from tau_coding.extensions.builtins.subagents.settings import (
    SubagentSettings,
    clamp_depth,
    load_subagent_settings,
)
from tau_coding.paths import TauPaths

if TYPE_CHECKING:
    from tau_coding.extensions.api import (
        CustomMessageView,
        ExtensionAPI,
        ExtensionContext,
        MessageRenderOptions,
    )
    from tau_coding.session import CodingSession

EXTENSION_NAME = "subagents"
TOOL_NAMES = frozenset({"agent", "get_subagent_result", "steer_subagent"})
NOTIFICATION_TYPE = "subagent-notification"
# A collapsed notification shows this many lines of the subagent's answer.
NOTIFICATION_PREVIEW_LINES = 3
SESSION_DIR_SUFFIX = ".subagents"
# Only completed messages and tool boundaries are forwarded live; streaming
# deltas stay inside the subagent.
FORWARDED_EVENT_TYPES = frozenset({"message_end", "tool_execution_start", "tool_execution_end"})
WAIT_POLL_SECONDS = 0.1
SHUTDOWN_GRACE_SECONDS = 5.0

SUBAGENT_PROMPT = """\
You are a subagent: another agent handed you one task. Work on it on your own; \
nobody reads your messages until you finish, and you cannot ask questions. \
When you are done, reply with a final message that contains everything the \
other agent needs (findings, answers, file paths, what you changed), because \
only that final message is passed back."""

AGENT_GUIDELINES = (
    "Use `agent` to hand a self-contained task to a subagent when it needs "
    "many steps or a lot of reading whose details you do not need. To run "
    "independent tasks in parallel, start them with `background: true` and "
    "keep working; a foreground `agent` call waits for its answer. Do small "
    "lookups yourself.",
    "A subagent starts with no memory of this conversation: write the task so "
    "it stands on its own, with the paths, names and constraints it needs.",
)

SubagentStatus = Literal["queued", "running", "done", "failed", "stopped"]
_ACTIVE: frozenset[str] = frozenset({"queued", "running"})


@dataclass(frozen=True, slots=True)
class ChildSessionRequest:
    """Everything needed to build one subagent's coding session."""

    session_id: str
    session_file: Path | None
    cwd: Path
    paths: TauPaths
    provider_name: str
    model: str
    thinking_level: str
    inference_provider: str | None
    inference_provider_mode: str
    project_trusted: bool
    allowed_tool_names: frozenset[str] | None = None
    project_extensions_enabled: bool = False


ChildSessionLoader = Callable[[ChildSessionRequest], Awaitable["CodingSession"]]


@dataclass(eq=False)
class SubagentRun:
    """One subagent: its identity, status, counters and live session."""

    id: str
    title: str
    task: str
    depth: int
    tool_call_id: str
    background: bool
    owner_key: str
    parent_id: str | None
    root_session_id: str | None
    session_file: Path | None
    model: str
    status: SubagentStatus = "queued"
    result: str | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None
    turns: int = 0
    tool_calls: int = 0
    activity: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost: float = 0.0
    session: CodingSession | None = None
    task_handle: asyncio.Task[None] | None = None
    pending_steers: list[str] = field(default_factory=list)
    stop_requested: bool = False
    awaited: bool = False
    holds_slot: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    # Captured when the run is created: the extension copy that created it
    # may be retired by `/reload` before the run starts.
    request: ChildSessionRequest | None = None

    @property
    def active(self) -> bool:
        return self.status in _ACTIVE

    def summary(self) -> dict[str, JSONValue]:
        """Return the wire summary used by events, RPC and the sidecar file."""
        return {
            "id": self.id,
            "title": self.title,
            "task": self.task,
            "depth": self.depth,
            "parentId": self.parent_id,
            "rootSessionId": self.root_session_id,
            "toolCallId": self.tool_call_id,
            "background": self.background,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "model": self.model,
            "sessionFile": str(self.session_file) if self.session_file else None,
            "createdAt": self.created_at,
            "startedAt": self.started_at,
            "endedAt": self.ended_at,
            "turns": self.turns,
            "toolCalls": self.tool_calls,
            "activity": self.activity,
            "usage": {
                "input": self.input_tokens,
                "output": self.output_tokens,
                "cacheRead": self.cache_read_tokens,
                "cacheWrite": self.cache_write_tokens,
                "cost": self.cost,
            },
        }


@dataclass(eq=False)
class SubagentTree:
    """Subagents started under one main session, sharing settings and slots."""

    key: str
    settings: SubagentSettings
    emit: Callable[[str, dict[str, JSONValue]], None]
    runs: dict[str, SubagentRun] = field(default_factory=dict)
    slots: asyncio.Semaphore | None = None
    # The live extension API of each session that started subagents, by
    # owner key; `/reload` replaces it, and notifications go through it.
    owners: dict[str, ExtensionAPI] = field(default_factory=dict)

    def semaphore(self) -> asyncio.Semaphore:
        if self.slots is None:
            self.slots = asyncio.Semaphore(self.settings.max_concurrent)
        return self.slots

    def descendants(self, run: SubagentRun) -> list[SubagentRun]:
        found: list[SubagentRun] = []
        frontier = [run.id]
        while frontier:
            parent = frontier.pop()
            for candidate in self.runs.values():
                if candidate.parent_id == parent:
                    found.append(candidate)
                    frontier.append(candidate.id)
        return found


# Trees by main-session key, and subagent session ids to their tree and run.
# Module-level so that subagents survive `/reload` of the extension and so a
# subagent's own copy of this extension can find the tree it belongs to.
_TREES: dict[str, SubagentTree] = {}
_LINEAGE: dict[str, tuple[SubagentTree, SubagentRun]] = {}


class SubagentsExtension:
    """One loaded copy of the extension, bound to one session's runtime."""

    def __init__(
        self,
        api: ExtensionAPI,
        *,
        paths: TauPaths,
        environment: Mapping[str, str],
        load_child: ChildSessionLoader | None = None,
    ) -> None:
        self._api = api
        self._paths = paths
        self._environment = dict(environment)
        self._load_child = load_child or load_child_session
        self._anonymous_key = f"anonymous-{uuid4().hex}"

    # -- setup -------------------------------------------------------------

    def register(self) -> None:
        api = self._api
        api.register_tool(self._agent_tool())
        api.register_tool(self._result_tool())
        api.register_tool(self._steer_tool())
        api.on("session_start", self._on_session_start)
        api.on("session_shutdown", self._on_session_shutdown)
        api.register_message_renderer(NOTIFICATION_TYPE, render_notification)
        api.register_rpc_command("get_subagents", self._rpc_list)
        api.register_rpc_command("get_subagent_messages", self._rpc_messages)
        api.register_rpc_command("steer_subagent", self._rpc_steer)
        api.register_rpc_command("stop_subagent", self._rpc_stop)
        api.register_rpc_command("set_subagents", self._rpc_set)

    # -- tree lookup -------------------------------------------------------

    def _session_key(self) -> str:
        return self._api.context.session_id or self._anonymous_key

    def _lineage(self) -> tuple[SubagentTree, SubagentRun] | None:
        session_id = self._api.context.session_id
        return _LINEAGE.get(session_id) if session_id is not None else None

    def _tree(self) -> tuple[SubagentTree, SubagentRun | None]:
        """Return this session's tree and, for a subagent, its own run."""
        lineage = self._lineage()
        key = self._session_key()
        if lineage is not None:
            lineage[0].owners[key] = self._api
            return lineage
        tree = _TREES.get(key)
        if tree is None:
            tree = SubagentTree(
                key=key,
                settings=load_subagent_settings(self._paths, self._environment),
                emit=self._api.emit_event,
            )
            _TREES[key] = tree
        else:
            # A reload replaced the extension copy; events go through it now.
            tree.emit = self._api.emit_event
        tree.owners[key] = self._api
        return tree, None

    def _apply_tool_visibility(self) -> None:
        tree, own_run = self._tree()
        if own_run is not None:
            hidden = own_run.depth >= tree.settings.max_depth
        else:
            hidden = not tree.settings.enabled
        self._api.set_disabled_tools(TOOL_NAMES if hidden else ())

    # -- lifecycle ----------------------------------------------------------

    async def _on_session_start(self, _event: object, _ctx: ExtensionContext) -> None:
        self._apply_tool_visibility()

    async def _on_session_shutdown(self, event: object, _ctx: ExtensionContext) -> None:
        if getattr(event, "reason", None) == "reload":
            return
        if self._lineage() is not None:
            return
        tree = _TREES.pop(self._session_key(), None)
        if tree is None:
            return
        handles = []
        for run in tree.runs.values():
            if run.active:
                self._stop(tree, run, notify=False)
            if run.task_handle is not None and not run.task_handle.done():
                handles.append(run.task_handle)
        if handles:
            with suppress(TimeoutError):
                await asyncio.wait(handles, timeout=SHUTDOWN_GRACE_SECONDS)
            for handle in handles:
                handle.cancel()
        # Children look themselves up here while they wind down, so the
        # lineage goes last.
        for run_id in tree.runs:
            _LINEAGE.pop(run_id, None)

    # -- tools ---------------------------------------------------------------

    def _agent_tool(self) -> AgentTool:
        return AgentTool(
            name="agent",
            label="Agent",
            description=(
                "Hand a task to a subagent: a fresh agent with the same tools and "
                "model that works on its own and returns its final answer. By "
                "default the call waits for the answer. With background: true it "
                "returns at once with an id, the subagent keeps working, and you "
                "get a <task-notification> message when it finishes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short label for the task, 3 to 6 words.",
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "Complete instructions. The subagent has not seen this "
                            "conversation, so include every detail it needs."
                        ),
                    },
                    "background": {
                        "type": "boolean",
                        "description": "Return immediately and notify on completion.",
                        "default": False,
                    },
                },
                "required": ["title", "task"],
            },
            execute_fn=self._execute_agent,
            prompt_snippet="Delegate a task to a subagent (foreground or background).",
            # On the tool, not the extension, so the guidance leaves the system
            # prompt whenever the tool is hidden (turned off, or deepest level).
            prompt_guidelines=AGENT_GUIDELINES,
        )

    def _result_tool(self) -> AgentTool:
        return AgentTool(
            name="get_subagent_result",
            label="Subagent result",
            description=(
                "Check on a subagent you started: its status and, once finished, "
                "its final answer. Set wait: true to block until it finishes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "The subagent id."},
                    "wait": {"type": "boolean", "default": False},
                },
                "required": ["id"],
            },
            execute_fn=self._execute_result,
            prompt_snippet="Check on or wait for a background subagent.",
        )

    def _steer_tool(self) -> AgentTool:
        return AgentTool(
            name="steer_subagent",
            label="Steer subagent",
            description=(
                "Send a message to a running subagent you started; it reads it "
                "before its next step."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "The subagent id."},
                    "message": {"type": "string"},
                },
                "required": ["id", "message"],
            },
            execute_fn=self._execute_steer,
            prompt_snippet="Send new instructions to a running subagent.",
        )

    async def _execute_agent(
        self,
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        tree, own_run = self._tree()
        title = _string(arguments.get("title")) or "Subagent"
        task = _string(arguments.get("task"))
        if not task:
            return _error("`task` is required.")
        if not tree.settings.enabled:
            return _error("Subagents are turned off for this session.")
        depth = (own_run.depth if own_run is not None else 0) + 1
        if depth > tree.settings.max_depth:
            return _error(
                f"Subagents cannot nest deeper than {tree.settings.max_depth} levels; "
                "do this task yourself."
            )
        background = arguments.get("background") is True
        run = self._create_run(
            tree,
            own_run,
            title=title,
            task=task,
            tool_call_id=tool_call_id,
            background=background,
        )
        run.task_handle = cast(
            "asyncio.Task[None]", self._api.run_in_background(self._run(tree, run))
        )
        if background:
            return AgentToolResult(
                content=_text(
                    f"Started background subagent {run.id} ({title}). You will get a "
                    "<task-notification> when it finishes; get_subagent_result "
                    "checks on it sooner."
                ),
                details=run.summary(),
            )
        async with self._yielding_slot(tree, own_run):
            cancelled = await _wait_for(run, signal)
        if cancelled:
            self._stop(tree, run, notify=False)
            await asyncio.shield(run.done.wait())
        return _run_result(run)

    async def _execute_result(
        self,
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        tree, own_run = self._tree()
        run = self._own_run(tree, _string(arguments.get("id")))
        if run is None:
            return _error("No subagent with that id was started here.")
        if arguments.get("wait") is True and run.active:
            run.awaited = True
            async with self._yielding_slot(tree, own_run):
                cancelled = await _wait_for(run, signal)
            if cancelled and run.active:
                run.awaited = False  # nobody is waiting now: notify after all
        if run.active:
            return AgentToolResult(
                content=_text(f"Subagent {run.id} is {run.status} ({run.turns} turns so far)."),
                details=run.summary(),
            )
        run.awaited = True
        return _run_result(run)

    async def _execute_steer(
        self,
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        tree, _own_run = self._tree()
        run = self._own_run(tree, _string(arguments.get("id")))
        if run is None:
            return _error("No subagent with that id was started here.")
        message = _string(arguments.get("message"))
        if not message:
            return _error("`message` is required.")
        if not self._steer(tree, run, message):
            return _error(f"Subagent {run.id} already finished ({run.status}).")
        return AgentToolResult(content=_text(f"Sent to subagent {run.id}."), details=run.summary())

    def _own_run(self, tree: SubagentTree, run_id: str) -> SubagentRun | None:
        run = tree.runs.get(run_id)
        if run is None or run.owner_key != self._session_key():
            return None
        return run

    # -- running a subagent ------------------------------------------------

    def _create_run(
        self,
        tree: SubagentTree,
        parent: SubagentRun | None,
        *,
        title: str,
        task: str,
        tool_call_id: str,
        background: bool,
    ) -> SubagentRun:
        run_id = uuid4().hex[:12]
        root_session_id = (
            parent.root_session_id if parent is not None else self._api.context.session_id
        )
        directory = self._transcript_dir(parent)
        run = SubagentRun(
            id=run_id,
            title=title,
            task=task,
            depth=(parent.depth if parent is not None else 0) + 1,
            tool_call_id=tool_call_id,
            background=background,
            owner_key=self._session_key(),
            parent_id=parent.id if parent is not None else None,
            root_session_id=root_session_id,
            session_file=directory / f"{run_id}.jsonl" if directory is not None else None,
            model=self._api.context.model,
        )
        run.request = self._child_request(run)
        tree.runs[run.id] = run
        _LINEAGE[run.id] = (tree, run)
        _write_sidecar(run)
        tree.emit("subagent_start", run.summary())
        return run

    def _transcript_dir(self, parent: SubagentRun | None) -> Path | None:
        if parent is not None:
            return parent.session_file.parent if parent.session_file is not None else None
        session_id = self._api.context.session_id
        if session_id is None:
            return None
        from tau_coding.session_manager import SessionManager

        record = SessionManager(self._paths).get_session(session_id)
        if record is None:
            return None
        return record.path.parent / f"{record.path.stem}{SESSION_DIR_SUFFIX}"

    async def _run(self, tree: SubagentTree, run: SubagentRun) -> None:
        session: CodingSession | None = None
        try:
            await tree.semaphore().acquire()
            run.holds_slot = True
            if run.stop_requested:
                raise asyncio.CancelledError
            run.status = "running"
            run.started_at = time.time()
            self._update(tree, run)
            assert run.request is not None
            session = await self._load_child(run.request)
            run.session = session
            await self._drive(tree, run, session)
        except asyncio.CancelledError:
            run.status = "stopped"
            if not run.stop_requested:
                raise
        except Exception as exc:  # noqa: BLE001 - one subagent must not break the parent
            run.status = "failed"
            run.error = str(exc) or type(exc).__name__
        finally:
            if run.holds_slot:
                run.holds_slot = False
                tree.semaphore().release()
            if run.status in _ACTIVE:
                run.status = "stopped"
            if run.status != "done":
                # Its own subagents have no one left to report to.
                for child in tree.descendants(run):
                    if child.active:
                        self._stop(tree, child, notify=False)
            run.session = None
            run.ended_at = time.time()
            run.activity = None
            # Record the end before closing the session: that close may be
            # cancelled at shutdown, and waiters need `done` either way.
            _write_sidecar(run)
            with suppress(Exception):
                tree.emit("subagent_end", run.summary())
            run.done.set()
            if run.background and not run.awaited:
                self._notify_parent(tree, run)
            if session is not None:
                with suppress(Exception):
                    await asyncio.shield(session.aclose())

    def _child_request(self, run: SubagentRun) -> ChildSessionRequest:
        context = self._api.context
        return ChildSessionRequest(
            session_id=run.id,
            session_file=run.session_file,
            cwd=context.cwd,
            paths=self._paths,
            provider_name=context.provider_name,
            model=context.model,
            thinking_level=context.thinking_level,
            inference_provider=context.inference_provider,
            inference_provider_mode=context.inference_provider_mode,
            project_trusted=context.project_trusted,
            allowed_tool_names=context.allowed_tool_names,
            project_extensions_enabled=context.project_extensions_enabled,
        )

    async def _drive(self, tree: SubagentTree, run: SubagentRun, session: CodingSession) -> None:
        runtime = session.extension_runtime
        notes: list[tuple[str, str | None, dict[str, JSONValue] | None]] = []

        def request_turn(
            content: str, custom_type: str | None, details: dict[str, JSONValue] | None
        ) -> None:
            notes.append((content, custom_type, details))
            run.wake.set()

        runtime.set_turn_requested_callback(request_turn)
        await session.emit_pending_session_start()
        if run.depth >= tree.settings.max_depth:
            session.set_disabled_tool_names(EXTENSION_NAME, TOOL_NAMES)
        for message in run.pending_steers:
            session.queue_steering_message(message)
        run.pending_steers.clear()
        last_text = await self._stream(tree, run, session.prompt(run.task))
        while not run.stop_requested:
            queued = session.continue_queued()
            if queued is not None:
                # Delivered while the last turn was ending.
                text = await self._stream(tree, run, queued)
                last_text = text if text is not None else last_text
                continue
            if notes:
                content, custom_type, details = notes.pop(0)
                text = await self._stream(
                    tree,
                    run,
                    session.prompt(
                        content, source="extension", custom_type=custom_type, details=details
                    ),
                )
                last_text = text if text is not None else last_text
                continue
            if run.pending_steers:
                # Steered while idle between turns: the message starts a turn.
                message = run.pending_steers.pop(0)
                text = await self._stream(tree, run, session.prompt(message))
                last_text = text if text is not None else last_text
                continue
            pending = runtime.background_tasks
            if not pending:
                break
            run.wake.clear()
            waiter = asyncio.ensure_future(run.wake.wait())
            try:
                async with self._yielding_slot(tree, run):
                    await asyncio.wait({*pending, waiter}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter.cancel()
        if run.stop_requested:
            run.status = "stopped"
            run.result = last_text
            return
        error = _last_assistant_error(session.messages)
        if error is not None:
            run.status = "failed"
            run.error = error
            run.result = last_text
            return
        run.status = "done"
        run.result = last_text or ""

    async def _stream(
        self,
        tree: SubagentTree,
        run: SubagentRun,
        events: AsyncIterator[object],
    ) -> str | None:
        last_text: str | None = None
        async for event in events:
            event_type = getattr(event, "type", None)
            if event_type == "turn_end":
                run.turns += 1
                self._update(tree, run)
            elif event_type == "tool_execution_start":
                run.tool_calls += 1
                run.activity = cast(str, getattr(event, "tool_name", None))
                self._update(tree, run)
            elif event_type == "tool_execution_end":
                run.activity = None
                self._update(tree, run)
            elif event_type == "message_end":
                message = getattr(event, "message", None)
                if isinstance(message, AssistantMessage):
                    usage = message.usage
                    run.input_tokens += usage.input
                    run.output_tokens += usage.output
                    run.cache_read_tokens += usage.cache_read
                    run.cache_write_tokens += usage.cache_write
                    run.cost += usage.cost.total
                    text = _assistant_text(message)
                    if text:
                        last_text = text
            if event_type in FORWARDED_EVENT_TYPES:
                tree.emit(
                    "subagent_event",
                    {"id": run.id, "event": _event_json(event)},
                )
        return last_text

    def _update(self, tree: SubagentTree, run: SubagentRun) -> None:
        tree.emit("subagent_update", run.summary())

    def _notify_parent(self, tree: SubagentTree, run: SubagentRun) -> None:
        body = run.result if run.status == "done" else (run.error or run.result or "")
        content = (
            "<task-notification>\n"
            f"<id>{run.id}</id>\n<title>{run.title}</title>\n<status>{run.status}"
            f"{_RESULT_START}{body}{_RESULT_END}"
        )
        with suppress(Exception):
            # The parent session may be gone (closed or replaced); then the
            # result stays available from the sidecar and the RPC commands.
            tree.owners.get(run.owner_key, self._api).send_custom_message(
                content,
                custom_type=NOTIFICATION_TYPE,
                details={"id": run.id, "title": run.title, "status": run.status},
            )

    @asynccontextmanager
    async def _yielding_slot(
        self, tree: SubagentTree, run: SubagentRun | None
    ) -> AsyncIterator[None]:
        """Free a subagent's concurrency slot while it only waits on others.

        Without this, subagents waiting on their own subagents would hold
        every slot and the ones they wait for could never start.
        """
        if run is None or not run.holds_slot:
            yield
            return
        semaphore = tree.semaphore()
        run.holds_slot = False
        semaphore.release()
        try:
            yield
        except BaseException:
            raise  # stopping or failing: don't wait for a slot to come back
        if run.stop_requested:
            return
        await semaphore.acquire()
        run.holds_slot = True

    # -- control ------------------------------------------------------------

    def _steer(self, tree: SubagentTree, run: SubagentRun, message: str) -> bool:
        if not run.active:
            return False
        session = run.session
        if session is not None and session.is_running:
            session.queue_steering_message(message)
        else:
            run.pending_steers.append(message)
            run.wake.set()
        return True

    def _stop(self, tree: SubagentTree, run: SubagentRun, *, notify: bool = True) -> bool:
        if not run.active:
            return False
        for child in tree.descendants(run):
            if child.active:
                child.stop_requested = True
                self._cancel(child)
        run.stop_requested = True
        if not notify:
            run.awaited = True
        self._cancel(run)
        return True

    @staticmethod
    def _cancel(run: SubagentRun) -> None:
        session = run.session
        if session is not None and session.is_running:
            session.cancel()
            run.wake.set()
        elif run.task_handle is not None and not run.task_handle.done():
            run.task_handle.cancel()

    # -- RPC ------------------------------------------------------------------

    def _rpc_tree(self) -> SubagentTree:
        tree, _own_run = self._tree()
        return tree

    def _rpc_run(self, params: Mapping[str, JSONValue]) -> tuple[SubagentTree, SubagentRun]:
        tree = self._rpc_tree()
        # `id` is the RPC request id, so commands name the subagent `subagentId`.
        run_id = _string(params.get("subagentId"))
        run = tree.runs.get(run_id)
        if run is None:
            raise ValueError(f"Unknown subagent: {run_id}")
        return tree, run

    async def _rpc_list(self, params: dict[str, JSONValue]) -> JSONValue:
        tree = self._rpc_tree()
        return {
            **tree.settings.to_json(),
            "subagents": [run.summary() for run in tree.runs.values()],
        }

    async def _rpc_messages(self, params: dict[str, JSONValue]) -> JSONValue:
        _tree, run = self._rpc_run(params)
        if run.session is not None:
            messages: Sequence[AgentMessage] = run.session.messages
        else:
            messages = await _read_messages(run.session_file)
        return {
            "id": run.id,
            "status": run.status,
            "messages": [_model_json(message) for message in messages],
        }

    async def _rpc_steer(self, params: dict[str, JSONValue]) -> JSONValue:
        tree, run = self._rpc_run(params)
        message = _string(params.get("message"))
        if not message:
            raise ValueError("message is required")
        if not self._steer(tree, run, message):
            raise ValueError(f"Subagent {run.id} already finished ({run.status})")
        return run.summary()

    async def _rpc_stop(self, params: dict[str, JSONValue]) -> JSONValue:
        tree, run = self._rpc_run(params)
        self._stop(tree, run)
        return run.summary()

    async def _rpc_set(self, params: dict[str, JSONValue]) -> JSONValue:
        tree = self._rpc_tree()
        settings = tree.settings
        enabled = params.get("enabled")
        if enabled is not None:
            if not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            settings = replace(settings, enabled=enabled)
        depth = params.get("maxDepth")
        if depth is not None:
            if not isinstance(depth, int) or isinstance(depth, bool):
                raise ValueError("maxDepth must be an integer")
            settings = replace(settings, max_depth=clamp_depth(depth))
        tree.settings = settings
        self._apply_tool_visibility()
        tree.emit("subagents_settings", settings.to_json())
        return settings.to_json()


# -- child session loading ---------------------------------------------------


async def load_child_session(request: ChildSessionRequest) -> CodingSession:
    """Build a subagent's coding session through the child-session seam."""
    from tau_agent.session import JsonlSessionStorage, SessionStorage
    from tau_coding.provider_config import ProviderConfigError, load_provider_settings
    from tau_coding.resources import TauResourcePaths
    from tau_coding.session import CodingSession, CodingSessionConfig
    from tau_coding.shell_config import ShellConfigError, load_shell_settings
    from tau_coding.thinking import normalize_thinking_level

    storage: SessionStorage
    if request.session_file is not None:
        request.session_file.parent.mkdir(parents=True, exist_ok=True)
        storage = JsonlSessionStorage(request.session_file)
    else:
        storage = _MemoryStorage()
    try:
        shell_prefix = load_shell_settings(request.paths).shell_command_prefix
    except ShellConfigError:
        shell_prefix = None
    paths = request.paths
    config = CodingSessionConfig(
        provider=None,
        model=request.model,
        storage=storage,
        cwd=request.cwd,
        resource_paths=TauResourcePaths(
            root=paths.home, cwd=request.cwd, agents_root=paths.agents_home, paths=paths
        ),
        session_id=request.session_id,
        provider_name=request.provider_name,
        requested_provider=request.provider_name,
        requested_model=request.model,
        inference_provider=request.inference_provider,
        inference_provider_mode=cast(
            "Literal['automatic', 'fixed']", request.inference_provider_mode
        ),
        provider_settings=load_provider_settings(paths),
        thinking_level_override=normalize_thinking_level(request.thinking_level),
        append_system_prompt=SUBAGENT_PROMPT,
        shell_command_prefix=shell_prefix,
        trust_override="approve" if request.project_trusted else "decline",
        # A subagent may use no tool its parent was not given (its own
        # subagent tools aside) and keeps the parent's project extensions.
        allowed_tool_names=(
            request.allowed_tool_names | TOOL_NAMES
            if request.allowed_tool_names is not None
            else None
        ),
        project_extensions_enabled=request.project_extensions_enabled,
    )
    try:
        return await CodingSession.load(config)
    except ProviderConfigError:
        # The parent's level is strict only where the model has thinking
        # modes; otherwise let the session pick the model's own default.
        return await CodingSession.load(replace(config, thinking_level_override=None))


class _MemoryStorage:
    """Append-only in-memory transcript for subagents of unsaved sessions."""

    def __init__(self) -> None:
        self.entries: list[SessionEntry] = []

    async def append(self, entry: SessionEntry) -> None:
        self.entries.append(entry)

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        self.entries.extend(entries)

    async def read_all(self) -> list[SessionEntry]:
        return list(self.entries)


# -- helpers -------------------------------------------------------------------


async def _wait_for(run: SubagentRun, signal: ToolCancellationToken | None) -> bool:
    """Wait for ``run`` to finish; return True if ``signal`` cancelled first."""
    while not run.done.is_set():
        if signal is not None and signal.is_cancelled():
            return True
        with suppress(TimeoutError):
            await asyncio.wait_for(run.done.wait(), WAIT_POLL_SECONDS)
    return False


def _run_result(run: SubagentRun) -> AgentToolResult:
    if run.status == "done":
        return AgentToolResult(content=_text(run.result or "(no answer)"), details=run.summary())
    text = f"Subagent {run.id} {run.status}"
    if run.error:
        text += f": {run.error}"
    if run.result:
        text += f"\n\nLast answer:\n{run.result}"
    return AgentToolResult(content=_text(text), details=run.summary(), is_error=True)


def _text(text: str) -> list[TextContent | ImageContent]:
    return [TextContent(text=text)] if text else []


def _error(text: str) -> AgentToolResult:
    return AgentToolResult(content=_text(text), is_error=True)


def _string(value: JSONValue | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _assistant_text(message: AssistantMessage) -> str:
    return "".join(
        block.text for block in message.content if isinstance(block, TextContent)
    ).strip()


def _last_assistant_error(messages: Sequence[AgentMessage]) -> str | None:
    for message in reversed(messages):
        if isinstance(message, AssistantMessage):
            if message.stop_reason == "error":
                return message.error_message or "The model returned an error."
            return None
    return None


def _model_json(value: object) -> JSONValue:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return cast(JSONValue, dump(mode="json", by_alias=True, exclude_none=True))
    return cast(JSONValue, value)


def _event_json(event: object) -> JSONValue:
    return _model_json(event)


def _write_sidecar(run: SubagentRun) -> None:
    """Persist the run summary next to its transcript (best effort, atomic)."""
    if run.session_file is None:
        return
    path = run.session_file.with_suffix(".json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.tmp")
        temp.write_text(json.dumps(run.summary(), ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass


async def _read_messages(session_file: Path | None) -> list[AgentMessage]:
    if session_file is None or not session_file.exists():
        return []
    from tau_agent.session import JsonlSessionStorage
    from tau_agent.session.memory import SessionState

    entries = await JsonlSessionStorage(session_file).read_all()
    return list(SessionState.from_entries(entries).messages)


# The notification wraps the answer between these; the renderer cuts it back out.
_RESULT_START = "</status>\n<result>\n"
_RESULT_END = "\n</result>\n</task-notification>"
# Status → (mark, colour, what the header says).
_NOTIFICATION_STATUS = {
    "done": ("✓", "green", "finished"),
    "failed": ("✗", "red", "failed"),
    "stopped": ("■", "yellow", "stopped"),
}


def _notification_result(content: str) -> str:
    start = content.find(_RESULT_START)
    if start < 0 or not content.endswith(_RESULT_END):
        return content
    return content[start + len(_RESULT_START) : -len(_RESULT_END)]


def render_notification(view: CustomMessageView, options: MessageRenderOptions) -> str:
    """Show a finished subagent as a short card instead of the raw XML.

    The model still reads the ``<task-notification>`` text; this only changes
    what frontends show: a status line with the title and, collapsed, the
    first lines of the answer.
    """
    details = view.details or {}
    title = str(details.get("title") or "Subagent")
    status = str(details.get("status") or "")
    mark, colour, verb = _NOTIFICATION_STATUS.get(status, ("•", "dim", status or "finished"))
    header = (
        f"[{colour}]{mark}[/{colour}] [bold]Subagent {verb}[/bold] [dim]·[/dim] {escape(title)}"
    )
    lines = _notification_result(view.content).strip().splitlines()
    hidden = 0
    if not options.expanded and len(lines) > NOTIFICATION_PREVIEW_LINES:
        hidden = len(lines) - NOTIFICATION_PREVIEW_LINES
        lines = lines[:NOTIFICATION_PREVIEW_LINES]
    rows = [header, *(f"  {escape(line)}" for line in lines)]
    if hidden:
        plural = "s" if hidden != 1 else ""
        rows.append(f"  [dim]… {hidden} more line{plural} (Ctrl+O to expand)[/dim]")
    return "\n".join(rows)


def setup(api: ExtensionAPI, context: BuiltInExtensionContext | None = None) -> None:
    """Load the subagents extension with its trusted runtime dependencies."""
    paths = context.paths if context is not None else TauPaths()
    environment = context.environment if context is not None else os.environ
    SubagentsExtension(api, paths=paths, environment=environment).register()


__all__ = [
    "EXTENSION_NAME",
    "NOTIFICATION_TYPE",
    "TOOL_NAMES",
    "ChildSessionLoader",
    "ChildSessionRequest",
    "SubagentRun",
    "SubagentSettings",
    "SubagentTree",
    "SubagentsExtension",
    "load_child_session",
    "render_notification",
    "setup",
]
