---
title: RPC protocol
description: Control Tau as a subprocess with Pi-compatible JSONL commands and events.
---

Run Tau as a headless subprocess:

```bash
tau --mode rpc [--provider NAME] [--model MODEL] [--cwd PATH] [--session ID]
```

RPC mode reads one JSON object per LF-terminated line from stdin and writes responses and
session events as compact JSON lines to stdout. Diagnostics use stderr. Clients may include an
`id`; the corresponding response echoes it. Event records are asynchronous and do not normally
carry request IDs.

```json
{"id":"1","type":"prompt","message":"Inspect this project"}
{"id":"1","type":"response","command":"prompt","success":true}
{"type":"agent_start"}
```

The protocol supports Pi-compatible prompting (`prompt`, `steer`, `follow_up`, `abort`), state
and message inspection, complete Pi-shaped model references, model and thinking cycling,
auto-compaction control, direct shell commands, HTML export, new/resumed sessions, entry cursors,
session statistics and trees, forking, last-assistant lookup, session naming, prompt
suggestions, command and tool discovery, and turning extensions on or off. Unknown commands and invalid arguments return `success: false` without stopping the
process.

Use `agent_settled`, not `agent_end`, to decide that a run is fully idle: retries, overflow
compaction, or queued continuations can follow `agent_end`.

## Extension commands and events

Extensions can add commands with `register_rpc_command` and report live state with
`emit_event`. Built-in commands always take precedence. An extension command receives the
request object without `type` and `id` and answers with a normal response. Extension events
are written as soon as they happen, between prompts too:

```json
{"type":"extension_event","extension":"subagents","event":"subagent_end","data":{"id":"3f2a","status":"done"}}
```

When an extension delivers a message while the session is idle (for example a background
subagent's `<task-notification>`), RPC mode starts a turn with it, streaming the usual events.
`--mode json` print mode writes the same `extension_event` records inline.

## Subagents

The built-in [subagents](/guides/subagents/) extension adds these commands. `id` stays the
request id, so a subagent is named by `subagentId`:

| Command | Fields | Response `data` |
| --- | --- | --- |
| `get_subagents` | — | `enabled`, `maxDepth`, `maxConcurrent`, and `subagents` (summaries, all levels) |
| `get_subagent_messages` | `subagentId` | `id`, `status`, `messages` (live, or read back from its transcript) |
| `steer_subagent` | `subagentId`, `message` | the subagent summary; fails once it finished |
| `stop_subagent` | `subagentId` | the summary; stops its own subagents too |
| `set_subagents` | `enabled?`, `maxDepth?` | the new settings; tools change from the next run |

```json
{"id":"7","type":"stop_subagent","subagentId":"3f2a9c1d0b4e"}
```

## Extensions

`get_extensions` lists every extension, built-ins included. `set_extension_enabled` saves the
change in `settings.json`, reloads extensions and returns the new list; it fails while a prompt
is streaming or for an unknown name.

```json
{"id":"1","type":"get_extensions"}
{"id":"1","type":"response","command":"get_extensions","success":true,"data":{"extensions":[{"name":"llama.cpp","source":"built-in","path":null,"state":"on"}]}}
{"id":"2","type":"set_extension_enabled","name":"llama.cpp","enabled":false}
```

`state` is `on`, `off` (turned off by settings or `--disable-extension`) or `failed` (import or
setup raised).

## Tools

`get_tools` lists the tools the model gets on its next run, in the order it sees them. `source`
is `builtin` for Tau's own tools and `extension` for a tool an extension registered, built-in
extensions included; `extension` names it (`null` for built-in tools). An extension tool that
replaces a built-in of the same name counts as the extension's. Tools an extension hides (such
as `agent` while subagents are off) are left out, and the list follows `set_extension_enabled`
and reloads.

```json
{"id":"1","type":"get_tools"}
{"id":"1","type":"response","command":"get_tools","success":true,"data":{"tools":[{"name":"read","description":"Read a file…","source":"builtin","extension":null},{"name":"agent","description":"Start a subagent…","source":"extension","extension":"subagents"}]}}
```

## Prompt suggestions

`suggest_prompt` asks the session's current model what the user might send next, for example to
show in an empty message box after `agent_settled`.

```json
{"id":"1","type":"suggest_prompt"}
{"id":"1","type":"response","command":"suggest_prompt","success":true,"data":{"suggestion":"Yes, run the tests","usage":{"input":310,"output":9,"cacheRead":18200,"cacheWrite":0,"cacheWrite1h":null,"reasoning":null,"totalTokens":18519,"cost":{"input":0.0,"output":0.0,"cacheRead":0.0,"cacheWrite":0.0,"total":0.0}}}}
```

`suggestion` is one line of at most 80 characters in the user's language, or `null` when nothing
useful comes to mind, no exchange has finished yet, or the last turn failed or was stopped.
`usage` has the shape of a message's `usage`, with `cost` in USD filled in when Tau knows the
model's prices, and is `null` when no request finished. Session statistics do not include it.

The request repeats the conversation, so it can reuse the provider's prompt cache, and it is
billed like any other. It adds nothing to the session, runs no tools and sends no events.

Other commands are served while it runs. A new prompt, another `suggest_prompt`, or replacing the
conversation (`new_session`, `switch_session`, `fork`) cancels it, and it answers with
`suggestion: null`. It fails while the agent is streaming and when the provider call fails.

## Framing

Split records only on LF (`\n`). A trailing CR is accepted for CRLF input. Unicode line
separators such as U+2028 and U+2029 are ordinary characters inside JSON strings. Records are
limited to 16 MiB.

## Minimal Node/Electron client

```js
import { spawn } from "node:child_process";

const tau = spawn("tau", ["--mode", "rpc"], { stdio: ["pipe", "pipe", "inherit"] });
tau.stdout.setEncoding("utf8");
let buffer = "";
tau.stdout.on("data", chunk => {
  buffer += chunk;
  for (;;) {
    const index = buffer.indexOf("\n");
    if (index < 0) break;
    const line = buffer.slice(0, index);
    buffer = buffer.slice(index + 1);
    console.log(JSON.parse(line));
  }
});
tau.stdin.write(JSON.stringify({ id: "1", type: "prompt", message: "Hello" }) + "\n");
```

RPC and TUI compaction preserve recent entries and return or persist the first pre-existing
retained entry as `firstKeptEntryId`, matching Pi. Session inspection emits modern compactions
in Pi's native shape without Tau's former replacement-id bridge. Older Tau records can lack a
boundary; inspection exposes those honestly as `customType: "tau.compaction"` entries instead
of fabricating Pi compaction metadata. Their legacy id lists remain usable for local replay but
are not added to the RPC wire format. When available, projected compaction and branch-summary
entries include Pi-compatible `usage` data from the request that generated the summary. Legacy
entries and heuristic fallback summaries omit the field.

Session inspection projects persisted `custom_message` entries in Pi wire
shape: `parentId`, `customType`, `content`, `details`, and `display`. Tau's local
session JSONL uses snake_case wrapper fields such as `parent_id` and
`custom_type`; clients should rely on the RPC shape rather than the storage
spelling.

Tau mirrors Pi where its public `CodingSession` has equivalent behavior. Direct `bash` is
supported, but `abort_bash` requires a future cancellable session API. Queue delivery modes,
retry controls, cloning, image prompts, and the extension UI request/response subprotocol remain
staged compatibility work. See `dev-notes/design/rpc-runtime-interchangeability-plan.md` for the
contract, completed frontend-critical phase, and remaining production phases.
