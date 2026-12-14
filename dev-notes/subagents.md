# Built-in subagents

Tau now ships subagents as a built-in extension (`tau_coding/extensions/builtins/subagents/`),
on by default. User docs: `website/content/guides/subagents.md`.

## What was added

### The extension

- Tools: `agent(title, task, background=false)`, `get_subagent_result(id, wait=false)` and
  `steer_subagent(id, message)`, plus two prompt guidelines on when to delegate.
- A subagent is a `CodingSession` built through the child-session seam
  (`dev-notes/child-session-seam.md`). It gets the parent's provider, model and thinking level,
  and trust through `trust_override`. The system prompt has a short subagent section appended.
  It loads extensions normally, so the built-in loads again inside it, which is how nesting works.
- **Trees.** Every subagent under one main session belongs to a `SubagentTree`, which holds:
  - the settings;
  - an `asyncio.Semaphore` (four at a time by default);
  - the host event channel (the main session's `emit_event`).

  Two module-level maps find a tree:
  - `_TREES` by the main session's id;
  - `_LINEAGE` by a subagent's session id, which is its run id.

  A subagent's copy of the extension uses `_LINEAGE` to see its depth and its tree. Because the
  state lives at module level, running subagents survive `/reload`.
- **Depth.** Depth counts levels below the main agent; the default is 2 and the maximum is 3. At
  the deepest level the three tools are hidden with `set_disabled_tools`, so the model never
  sees them.
- **Slots.** A subagent that only waits frees its slot meanwhile and takes it back afterwards. It
  waits in two cases:
  - a foreground `agent` call, or `get_subagent_result(wait)`;
  - its own background subagents.

  Without this, parents waiting on their children would fill every slot and deadlock.
- **Background runs.** These finish with a `send_custom_message` of type
  `subagent-notification`; when the parent is idle, it starts a turn. The model reads the
  `<task-notification>` XML; a message renderer for that type shows frontends a status line
  and a preview of the answer instead (the TUI, and text print mode). A subagent keeps its own
  session open until its background subagents finish and the turns they request have run.
- **Persistence.** For a saved main session, each subagent's transcript is stored at
  `<session>.subagents/<id>.jsonl`, at every depth in one flat folder, with a summary sidecar
  `<id>.json`.
  - These sessions are not indexed, so `/resume` does not list them.
  - Nothing is written to the parent transcript while it runs. The links are the sidecar and
    the tool result's `details`.

### Host seams (generic, in core)

| Seam | Where | Used for |
| --- | --- | --- |
| `ExtensionAPI.emit_event(name, data)` → `ExtensionRuntime.set_host_event_listener` | api/runtime | Live subagent state to clients |
| `ExtensionAPI.register_rpc_command(name, handler)` → `ExtensionRuntime.rpc_command` | api/runtime/rpc | `get_subagents`, `stop_subagent`, … |
| `ExtensionAPI.run_in_background(coro)` → `ExtensionRuntime.background_tasks` | api/runtime/cli | `tau -p` waits for background subagents |
| `ExtensionAPI.set_disabled_tools(names)` → `CodingSession.set_disabled_tool_names(owner, names)` | api/session | Depth limit, `--no-subagents`, `set_subagents` |

Headless hosts now also install the turn-requested callback:
- RPC mode starts a turn when an extension delivers a message while the session is idle, the
  same way the TUI already did.
- Print mode queues such turns and runs them before it exits.

Reload and session replacement carry the host callbacks over to the new runtime.

`set_disabled_tool_names` keeps the full composed tool list. It filters out the union of every
owner's set and rebuilds the system prompt from the session's current resources. The harness
snapshots its tools when a run starts, so a change applies from the next run.

Hiding survives `/reload` (except for owners the reload removed) and is taken over from the
replacement on `/new` and resume.

### Edges the hosts handle

- **Late messages.** A message queued while a run is ending (after its last follow-up check,
  before it reports idle) would wait for the next prompt. `CodingSession.continue_queued()` runs
  such messages as steering. RPC calls it when its last prompt task ends; print mode and a
  subagent's own loop call it between turns.
- **Turn races in RPC.** A prompt counts as starting from its command until its first event, and
  an extension turn arriving then is queued as a follow-up instead of starting a second run.
  After stdin EOF the server removes its turn callback and event listener.
- **Reload.** Runs capture their child-session request when created, and notifications go
  through the live extension copy of the session that started them (`SubagentTree.owners`), so a
  `/reload` neither fails queued runs nor drops notifications.
- **Ending.** `_run` records the end (sidecar, `subagent_end`, `done`) before it closes the
  child session, stops the descendants of a run that did not finish, and a stopped or cancelled
  waiter doesn't wait to take its slot back.
- **Limits.** Children inherit `allowed_tool_names` (plus the subagent tools) and
  `project_extensions_enabled` through two new read-only `ExtensionContext` properties.

## How it maps to Pi

Pi's own subagent support is the third-party
[pi-subagents](https://github.com/tintinweb/pi-subagents), which Tau's community port
[tau-subagents](https://github.com/rian-dolphin/tau-subagents) follows. This built-in keeps its
tool names and its `<task-notification>` flow. It drops these:
- agent types;
- worktree isolation;
- memory;
- scheduling.

It adds these:
- persisted transcripts;
- the headless surface Tau's desktop host needs.

`emit_event`, `register_rpc_command` and `set_disabled_tools` play the roles of Pi's
`pi.events`, RPC extension UI and `setActiveTools`, in a smaller form.

## Settings

The sources, in order (later wins):
1. built-in defaults;
2. the `subagents` object in `~/.tau/settings.json`;
3. the `TAU_SUBAGENTS` and `TAU_SUBAGENTS_MAX_DEPTH` environment variables (`--no-subagents` and
   `--subagents-depth` set them);
4. per live session, the `set_subagents` RPC command.

## Tests

- `tests/test_extension_host_seams.py` covers the four seams through RPC, print mode and the
  session.
- `tests/test_subagents_extension.py` drives a parent and its subagents with a provider scripted
  per conversation. It covers foreground and background runs, nesting and depth limits, the
  concurrency queue, stop, steer, waiting for a result, shutdown and settings, plus the edges
  above: reload, late messages, `/new` and the tool allowlist.
- The suite leaves the built-in out unless a test is marked `@pytest.mark.subagents` (fixture in
  `tests/conftest.py`). Its tools would otherwise change every exact tool list and system prompt
  asserted elsewhere.
