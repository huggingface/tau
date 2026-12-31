---
title: Slash commands
description: Every in-session slash command in the Tau TUI.
---

Type these inside the interactive [TUI](/guides/tui/). Open the searchable
command palette with **Ctrl+K**.

| Command | Description |
| --- | --- |
| `/quit` | Exit the session |
| `/new` | Start a new session |
| `/session` | Show session info and stats (model, cwd, tools, skills, context) |
| `/system` | Show the active system prompt grouped by source without adding it to context or session history |
| `/compact [instructions]` | Summarize and compact the active context |
| `/export [--format html\|jsonl] [dest]` | Export the current session |
| `/resume [session-id]` | Resume a previous session, or open the picker |
| `/tree` | Branch from an earlier point in the session tree |
| `/name <new name>` | Rename the current session and, in supported terminals, the terminal tab title |
| `/model` | Refresh provider catalogs and open the model picker |
| `/tools` | Browse active tools and open their full descriptions |
| `/extensions` | List every extension, built-ins included, and turn them on or off (saved in `settings.json`, applied with a reload) |
| `/scoped-models` | Refresh provider catalogs and choose favorite models for the Ctrl+P / Shift+Ctrl+P quick-cycle |
| `/theme [name]` | Show or set the TUI theme |
| `/login [provider]` | Connect a built-in provider with OAuth or an API key; Anthropic uses `anthropic-subscription` or `anthropic-api` |
| `/local` | Choose and manage a registered local backend; interactive-only. Compatible llama.cpp routers add explicit load/unload, Hugging Face GGUF search, and server-side download actions with confirmation and reconciliation. |
| `/sidebar` | Toggle the sidebar for this session without changing `tui.json` |
| `/logout [provider]` | Remove saved credentials for a provider |
| `/reload` | Reload local skills, prompts, extensions, and project context |
| `/learn` | Review the settled session and save durable memory entries and lessons for future sessions |
| `/prompts` | Search loaded prompt templates; press Enter to insert an invocation or Ctrl+E to edit the file |
| `/hotkeys` | Show the keyboard shortcuts |
| `/skills` | Open a searchable picker of loaded skills and insert a selection into the prompt |
| `/skill:<name> [request]` | Expand a loaded skill into your prompt |

`/system` labels contiguous prompt sections with their origin, including Tau's
built-in prompt, `SYSTEM.md` and `APPEND_SYSTEM.md` files, project instruction
files, skills, extension sections, and runtime date/cwd values. In the TUI,
each section uses a separate faint background matching its source-name color.
If the active prompt no longer matches Tau's deterministic composition, Tau conservatively
shows one runtime-composed source instead of guessing.

> [!NOTE] Live HTML exports include the system prompt
> `/export` includes the current system prompt in a collapsed section when it
> creates HTML. Review it before sharing because it may expose project
> instructions or other local context. JSONL exports do not include the prompt.
> Offline `tau export` from stored JSONL cannot recover it and omits the section.
> The HTML export's **Usage** view charts token and cache activity. Its prompt-input
> chart marks compactions, model and thinking-level changes, and branch summaries
> against the next model request so cache changes have session context.

> [!NOTE] `/skill:` is special
> `/skill:<name>` is a *prompt-expansion* path, not a normal command — Tau expands
> the named skill into your prompt and runs it as a turn. Its optional request may
> start on the same line or on following lines. See
> [Skills & prompt templates](/guides/skills-and-prompts/).

Only registered commands are consumed locally. Other slash-prefixed input, including
absolute paths such as `/tmp` or `/Users/me/file.png`, is sent to the model as a normal
prompt.

Related:

- **Thinking mode** is keyboard-driven, not a slash command — see
  [Keyboard shortcuts](/reference/keybindings/) and [Managing context](/guides/context/#thinking-modes).
- **Prompt templates** use slash invocations (for example, `/wt …`). Use `/prompts` to search loaded templates, insert an invocation without submitting it, or edit a selected template with **Ctrl+E**.
