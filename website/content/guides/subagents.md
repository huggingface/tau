---
title: Subagents
description: Let the agent hand tasks to subagents that work on their own, in the foreground or the background.
---

Tau ships a built-in **subagents** extension, on by default. It gives the model
an `agent` tool that hands a task to a *subagent*: a fresh agent with the same
model, thinking level, tools and project trust, that works on its own and
returns one final answer. Use it to keep long investigations out of the main
conversation, or, with `background: true`, to run independent tasks in
parallel. A subagent gets no tool its parent lacks: a `--tools` allowlist and
`--project-extensions` carry over.

```text
> Use subagents to compare how the three services handle retries.
```

## Tools

| Tool | What it does |
| --- | --- |
| `agent(title, task, background=false)` | Starts a subagent. In the foreground the call waits for the answer. With `background: true` it returns an id at once and the subagent keeps working. |
| `get_subagent_result(id, wait=false)` | Status and, once finished, the answer of a subagent this agent started. `wait: true` blocks until it finishes. |
| `steer_subagent(id, message)` | Sends a message that a running subagent reads before its next step. |

A subagent starts with no memory of the conversation, so the model writes each
task to stand on its own. When a background subagent finishes, the agent gets a
`<task-notification>` message with its status and answer; if the agent is
idle, that message starts a new turn. The transcript shows it as a short card:
the status, the title and the first lines of the answer (Ctrl+O shows all of
it), while the model reads the full message. A result fetched with
`get_subagent_result(wait: true)` is not notified again.

## Nesting and limits

- **Depth.** Subagents may start their own subagents. Depth counts levels
  below the main agent: with the default of 2, the main agent starts a
  subagent, that subagent may start one more, and the deepest level does not
  get the tools. The range is 1–3.
- **Concurrency.** At most four subagents run at once across all levels; more
  wait in a queue. A subagent that is only waiting on its own subagents frees
  its slot meanwhile.
- **Model.** A subagent always uses its parent's provider, model and thinking
  level.

## Turning subagents off or changing the depth

```bash
tau --no-subagents            # no agent tools for this run
tau --subagents-depth 3       # allow one more level
```

The flags set `TAU_SUBAGENTS=0` and `TAU_SUBAGENTS_MAX_DEPTH`, which you can
also export yourself. For a lasting default, add a `subagents` object to
`~/.tau/settings.json`:

```json
{ "subagents": { "enabled": true, "maxDepth": 2, "maxConcurrent": 4 } }
```

Flags and environment variables override the file. Headless clients can change
`enabled` and `maxDepth` for one live session with the `set_subagents`
[RPC command](/reference/rpc/#subagents); the tool list changes from the next
run, and subagents already running keep going.

To remove the extension altogether (no tools, no RPC commands), turn it off in
`/extensions` or list it in `settings.json` as
`{"extensions": {"disabled": ["subagents"]}}`; `--disable-extension subagents`
does the same for one run. See [Turning extensions off](/guides/extensions/#turning-extensions-off).
A client that relies on subagents, whatever the user chose, can start Tau with
`TAU_ENABLED_EXTENSIONS=subagents TAU_SUBAGENTS=1`.

## Where transcripts go

Each subagent's conversation is a normal Tau session transcript saved next to
the main session's file:

```text
~/.tau/sessions/<project>/<session-id>.jsonl
~/.tau/sessions/<project>/<session-id>.subagents/<subagent-id>.jsonl
~/.tau/sessions/<project>/<session-id>.subagents/<subagent-id>.json
```

The `.json` file summarizes the subagent: title, task, depth, parent subagent,
the tool call that started it, status, final answer, timestamps, turns and
token usage. Subagent transcripts are not listed in `/resume`.

## Print mode and scripts

`tau -p` waits for background subagents, and for the turns their notifications
start, before it exits. In `--mode json`, subagent progress appears inline as
`extension_event` records (see below).

## Headless clients

In [RPC mode](/reference/rpc/#subagents) and `--mode json` the extension
reports progress as `extension_event` records with `"extension": "subagents"`:

| Event | When |
| --- | --- |
| `subagent_start` | A subagent was created (status `queued`). |
| `subagent_update` | It started running, started or finished a tool call, or finished a turn. |
| `subagent_event` | One of its own events: `message_end`, `tool_execution_start` or `tool_execution_end`, under `event`, with its `id`. |
| `subagent_end` | It finished: `done`, `failed` or `stopped`. |
| `subagents_settings` | `set_subagents` changed the settings. |

Every event except `subagent_event` carries the subagent summary (the same
shape as the `.json` file): `id`, `title`, `task`, `depth`, `parentId`,
`rootSessionId`, `toolCallId`, `background`, `status`, `result`, `error`,
`model`, `sessionFile`, `createdAt`, `startedAt`, `endedAt`, `turns`,
`toolCalls`, `activity` and `usage`.
