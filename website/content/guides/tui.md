---
title: The interactive session
description: Get fluent in Tau's terminal UI — prompting, steering, the command palette, tool output, and pickers.
---

Running `tau` with no arguments opens the interactive terminal UI (TUI). This is
where most work happens. This guide covers the moving parts; for the exact keys
see [Keyboard shortcuts](/reference/keybindings/).

## Sending a prompt

Type into the prompt box at the bottom and press **Enter** to submit. The editor
has no highlighted background; thin rules above and below frame it and change
color to reflect shell mode without boxing it in. While the agent is working,
the `τ` beside the prompt becomes a gently pulsing braille-dot spinner (`⣾⣽⣻⢿`) and
returns to `τ` when the run ends.
**Shift+Enter** inserts a newline for multi-line prompts. If your terminal cannot
distinguish it from Enter, remap `insert_newline` in `~/.tau/tui.json`; see
[Keyboard shortcuts](/reference/keybindings/#prompting). Tau streams the
assistant's reply above the prompt, showing tool calls as they run. When OpenAI
returns several reasoning-summary parts, Tau keeps them as separate Markdown
paragraphs rather than joining their headings together. In supported terminal
emulators, Tau also updates the tab title: named sessions show as
`τ | <name>`, and active runs add an animated running indicator so you can see
work continuing from another tab. When a run fully settles while Tau's terminal
surface is unfocused, Tau emits a desktop notification by default on supported
terminals: OSC 9 for Ghostty, iTerm2, and MinTTY, and OSC 99 for Kitty. Unknown
terminals are left untouched. Set `turn_notification` to `"bell"` to let the
terminal mark the tab or apply its configured bell behavior instead, or `"off"`
to disable notifications. BEL and operating-system desktop notifications may
produce sounds according to the user's terminal and system settings; see
[Configuration](/reference/configuration/#tui-settings).

Chat Completions providers can interleave reasoning and answer fragments (for
example, DeepSeek through Hugging Face). Tau keeps each channel in one continuous
block while streaming and saving the reply, rather than splitting sentences at
channel switches. Previously saved replies retain their original block layout.

Clicking anywhere in the window returns focus to the prompt, so you can scroll
the transcript and keep typing without tabbing back.

If a provider request fails after retries, Tau shows the failure as an explicit
error block in the transcript, using the provider's own error message (for
example `server_is_overloaded` details instead of a generic failure). The block
includes a diagnostic log path and a reminder that the run ended. You can submit
another prompt without starting a new session; empty failed provider turns are
retained for diagnostics but are not replayed to the model as invalid
conversation history.

## Cancelling and steering a run

While the agent is working you don't have to wait:

- **Esc** cancels the active run. Cancellation is treated as an intentional stop,
  not an error.
- **Enter** (while running) queues your text as **steering** — extra guidance
  applied to the current run.
- **Alt+Enter** queues a **follow-up** — a prompt that waits until the current
  run would otherwise finish.
- Press **Up** on an empty prompt while running to pull the most recently queued
  follow-up back into the prompt for editing.

## The command palette and slash commands

In-session commands start with `/`. Open the **command palette** with **Ctrl+K**
to search and run them. Common ones:

- `/session` — show model, tools, skills, and context usage for the session. Text selected in this modal is copied to the clipboard automatically.
- `/system` — show the active system prompt grouped by source in the transcript without adding it to context or session history
- `/model` — pick the active model
- `/tools` — search active tools by origin and open their full descriptions
- `/extensions` — turn extensions on or off, built-ins included
- `/compact` — summarize and shrink the context
- `/resume`, `/tree` — open previous sessions or branch from history
- `/prompts` — search prompt templates, insert an invocation, or edit the template file with **Ctrl+E**
- `/hotkeys` — show the keyboard shortcuts
- `/local` — choose and manage a registered local backend
- `/sidebar` — show or hide the sidebar for this session

When slash-command autocomplete is open, **Enter** applies the highlighted
suggestion without submitting it; use the arrow keys first to choose a different
suggestion. **Tab** also applies the highlighted suggestion.

The full list is in the [Slash commands reference](/reference/slash-commands/). For local inference, see the [local backends guide](/guides/local-inference/).

### Local backends

`/local` first opens an explicit backend chooser. One backend is preselected but
still requires confirmation; a recommended backend is only a marker. Tau's
built-in `llama.cpp` backend automatically probes its one effective
saved/environment/default endpoint; **Configure** accepts another URL and an
optional secret key. It renders models and backend actions as separate
arrow-key navigable sections. Only the focused section shows a `focused` marker,
accent border, and highlighted row; Tab switches sections directly. Enter
selects from the focused section and Escape closes. Expensive
load/download operations require a separate confirmation with model details,
and active downloads show a full-width block bar with router-reported byte
progress, including after reopening `/local`. The actions section exposes
Hugging Face search/download, explicit active-download
cancellation, status, refresh, Doctor, and reset; the model section owns load,
use, and unload.

Configure, refresh, status, Doctor, and reset work asynchronously, show
structured progress/diagnostics, and are cancelled when the screen closes. A
server-side download instead continues in llama.cpp when `/local` closes.
Cached model snapshots remain visible as stale during server downtime.
State-changing actions require an idle agent. Reset does not stop llama.cpp or
delete model files; credential deletion is separately confirmed. For explicit
startup and troubleshooting, see the [local inference guide](/guides/local-inference/).

## Running shell commands directly

You can run a shell command yourself without asking the model:

- `!<command>` runs it in the session's working directory **and** records the
  command and output in the conversation context.
- `!!<command>` runs it and shows the output **without** adding it to context.

Shell commands are non-interactive: their stdin is disconnected from the TUI.
Programs that require an interactive terminal should be run in a separate terminal.

As soon as the input starts with `!`, the whole input and its top and bottom rules turn
the same amber/orange color as a tool while it is running, and the `τ` prompt
prefix becomes a matching `$`, so you can tell at a glance that submitting will
execute a shell command instead of messaging the model.

While typing a path after `!`/`!!`, press **Tab** to complete filenames from the
working directory. Dot-prefixed paths such as `.env` and `.agents/` are included.

> [!NOTE] Aliases
> These commands (and the agent's `bash` tool) run in a non-interactive shell, so
> your `~/.zshrc`/`~/.bashrc` aliases aren't loaded automatically. To use your own
> aliases, set a `shellCommandPrefix` — see
> [Shell settings](/reference/configuration/#shell-settings).

## Referencing files with `@`

Type `@` in the prompt to open file suggestions from the project tree, and insert
a path like `@src/app.py`. Use an explicit parent-relative path such as `@../` to
complete files and directories outside the project root. External completion
follows only the path you type instead of scanning the surrounding filesystem.
Dot-prefixed content such as `.env` and `.agents/` is included. Tau still skips
known metadata and generated directories such as `.git`, `.venv`, `node_modules`,
`__pycache__`, `build`, and `dist`. Press **Tab** to insert the highlighted file;
press **Enter** to submit exactly what you typed without inserting it. The same
rule applies to `@` suggestions in skill and custom-prompt argument text.

## Dropping files into the prompt

Drag one or more files from your file manager onto the terminal window and Tau
inserts their filesystem paths into the prompt at the cursor, separated by
spaces. Paths that contain spaces are quoted automatically, and any text you
already typed is preserved. This works anywhere over the TUI, not just above
the input box, because the terminal delivers the drop as text input.

Drops are also accepted from sources that do not give the terminal keyboard focus
first, such as the macOS Dock's Downloads stack.

## Pasting screenshots from the macOS clipboard

Press **Ctrl+V** in the prompt after copying an image or taking a screenshot to
the clipboard. Tau saves the image as a temporary
`tau-clipboard-<uuid>.png` file and inserts its path at the cursor, matching the
path-based workflow used for dropped files. If the clipboard contains no image,
Ctrl+V pastes its text instead. The shortcut can be remapped with the
`paste_clipboard` keybinding.

This native clipboard-image shortcut currently requires macOS. The image is sent
when the agent reads the temporary path, so the active model must support image
input. Tau does not render the image inline in the terminal.

## Tool output

Tool calls keep a static marker in the transcript while they run: orange means
in progress, green means success, and red means failure. That status color applies
to the semantic description, such as `Running tests` or `Read 5 files`; command
snippets, arguments, and file lists stay neutral gray. The prompt-area activity
indicator provides the run-wide animation without adding a second spinner to each
tool row.

Adjacent built-in tool calls from one model response share one transcript block,
with one compact line per logical action. Each line retains its own status color,
and adjacent reads, edits, or writes remain clustered under one headline with
every file path listed beneath it. File paths for `read` and `edit` calls are
displayed relative to the session working directory, even when the model passes
an absolute path, so the transcript stays compact. Expanded groups retain each
invocation and result: edit and write rows show their patch or written content,
and read rows show a preview of each file. The collapsed path list keeps each
read's line range as `file:start-end`. The complete block remains one selectable
text surface, including across line boundaries.

Same-tool runs continue across consecutive narration-free responses, so a
provider that serializes one call at a time still produces one block. Assistant
text or thinking, a different tool, a failed call, and a new user prompt all end
the run. A run stops growing after eight rows and the next call starts a fresh
block. Each file-group member counts toward this limit, including groups inside
mixed-tool blocks. Extension tools, custom rendered call cards, and skill loads
remain separate.

Tool results (like long `read` or `bash` output) render as compact previews so
the transcript stays readable. Tau requires the model to give each `bash` call a
brief description such as `Running tests`. Tau shows that description in full;
collapsed rows never show command text. Press **Ctrl+O** to keep the description
visible and reveal the exact command
and result beneath it. Malformed provider output,
custom integrations, and older sessions can still lack a description; those calls
show the generic `Running shell command` label until expanded.

When one model response reads or edits several files, adjacent calls of the same
type share one group. The group lists every path, reports progress as results
arrive, and shows an aggregate failure count when needed. Consecutive
narration-free responses continue the same group; shell calls and extension tools
remain separate.

Toggle a group into its individual call list with **Ctrl+O**. Expanded read rows
show each file's preview, so the group still answers what was read instead of
hiding the contents. The same toggle reveals exact shell commands and full output
for other tools. Compaction and grouping affect only the TUI display; execution,
session history, and print-mode transcripts retain every complete call and
result.

Markdown link hover styling underlines only the linked text, never the rest of its
row. The transcript renders local Markdown links like `[app](file:///src/app.py)`
the same way as `[app](/src/app.py)`.

User message blocks use the same theme background as the prompt field and sidebar,
with light vertical padding so they read as blocks rather than highlighted lines.
This visually ties submitted prompts to the composer.

## Long sessions

Tau keeps long transcripts responsive by mounting only a window of messages in
the terminal at once. Your complete session remains in display state and durable
history. When older or newer messages are outside the current window, a small
boundary row appears; keep scrolling toward it to page through the rest of the
conversation.

Paging does not summarize, delete, or compact context. Use `/compact` separately
when you want to reduce what is sent to the model.

## Picking models and themes

- **`/model`** opens the model picker from cached/bundled models immediately,
  then refreshes catalogs in the background after the picker first renders.
  Its model list renders only visible rows and updates the open list. Closing
  either model picker stops its in-progress catalog refresh; cancelling a
  scoped-model picker does not rebuild the sidebar unnecessarily. The
  account-scoped Codex snapshot is also reused across sessions, and `/model`
  refreshes it.
- **`/scoped-models`** opens the favorite-model picker and refreshes provider
  catalogs in the background too, so newly discovered Codex models can be
  scoped without opening `/model` first. Use `tau update --models` to force
  public-catalog refresh or `TAU_OFFLINE=1` to disable catalog network access.
- **Ctrl+P** quickly cycles forward through your *scoped* (favorite) models;
  **Shift+Ctrl+P** cycles backward. Neither opens the picker. Manage that list
  with `/scoped-models` or by pressing `Space` on a model in the `/model` picker.
- Model and thinking selections update the status display immediately. Tau records
  only the final selections when you send the next message, before that message
  enters session history. It then remembers the selected model and any explicitly
  chosen thinking level for that provider/model pair. Unsent selections disappear
  when you restart and leave saved defaults unchanged; automatic thinking
  coercion during model preview is not remembered. If the selected model cannot
  be prepared, Tau reports an error instead of sending with the old model.
- **`/theme`** switches between `tau-dark`, `tau-light`, `high-contrast`, and
  any custom themes you have installed. Each theme uses one shared selection
  palette for prompt autocomplete and modal lists such as `/resume`. In
  `tau-dark`, the aqua selection color is also the global accent used for
  headings, prompt activity, and other emphasized UI. `tau-light` uses a deep
  teal accent for headings and list markers against its white background. See
  [Themes](/guides/themes/).

## The sidebar

On wide-enough terminals Tau shows the session name prominently without a
redundant section label, followed by active-branch
turn and tool-call totals, provider-reported token usage, average effective
output speed and TTFT, latest-request and session prompt-cache hit rates, estimated cost,
automatic-compaction threshold,
and loaded tools, skills, prompt templates, extensions, and context files such as
`AGENTS.md`. Tool and extension names use compact comma-separated lists limited
to three rendered lines. Skills and prompt templates are grouped under their
resource origins (for example, `./.tau/skills`, `~/.agents/skills`, or
`./.tau/prompts`). These two sections start collapsed and show their loaded-item
counts in the headings. The skills heading also shows the estimated token cost of
the loaded skill index in the system prompt; full skill instructions enter context
only when that skill is invoked. Click either heading (or focus it and press
**Enter**) to expand or collapse that section independently, so both lists can
remain open when needed. Every loaded skill or prompt is shown while its section
is expanded. The **Context** section lists project instructions and existing
files passed through `--append-system-prompt`; literal append arguments do not
create rows. Click a skill, prompt template, or context-file row to replace the
transcript with a main-area editor. Use the **arrow keys** to move the editing
cursor. **Ctrl+S** writes the edited contents to disk and reports success or
failure without closing the editor. Tau refuses to overwrite a file changed on
disk after it was opened, and blocks switching to another sidebar file while
the current editor has unsaved changes. Save or close that file first.
**Escape** closes the editor and restores the transcript. Run **`/reload`**
after saving when you want the active session to use a changed discovered
resource. Files supplied through `--append-system-prompt` are read only at
startup, so restart Tau after editing one to update the effective prompt.
Skill rows open only that skill's
main `SKILL.md`; supporting files in the skill directory are not exposed in the
sidebar yet. Editable rows highlight and underline on hover. Model-visible skills
use a solid bullet (`•`), while user-only skills with
`disable-model-invocation: true` use a hollow bullet (`◦`). If
the sidebar content is
taller than the available space, scroll it to see the remaining resource groups;
the Tau version mark stays pinned at the bottom. Project instruction files in
**Context** use a bullet list with one path per line, limited to five entries;
all explicit CLI append files follow those rows. When Tau loads a
`SYSTEM.md` replacement or `APPEND_SYSTEM.md` addition from a user or project
`.tau` directory, a separate **system prompt** section lists each active file.
Tau omits that section when no system-prompt files are active. Truncated sections
end with `...(X more)` showing how many entries are hidden. Project resource paths
are relative to the working directory; resources loaded from the home directory
start with `~/`, while other resources loaded from outside the project use their
full path.

The wider, borderless sidebar uses the prompt field's background color, bright
section headings, quieter gray values, and keeps Tau's versioned `τ = 2π` mark
pinned to its bottom edge. Tau does not render separate
top-header or shortcut-footer rows. Named sessions remain visible in the sidebar
and terminal tab title; `/hotkeys` lists shortcuts when needed. The sidebar hides
automatically when the terminal is small, while the tab title continues to
identify the session.

`avg TPS` divides provider-reported output tokens by the accumulated time Tau
spends awaiting provider stream events. That includes provider queueing, network
waits, prefill, and time to first output, but excludes Tau's rendering and
persistence work between stream pulls. TPS is token-weighted across timed
responses rather than an average of per-response rates. `avg TTFT` is the
arithmetic mean of provider-wait time through Tau's first text, thinking, or
tool-call output event. Timing is persisted on new assistant messages. Older
history still counts toward cumulative token usage and cost but is omitted from
both performance metrics.

Cumulative usage and cost cover the active branch, including history replaced by
compaction and the model requests used to generate compaction or branch summaries.
Heuristic summary fallbacks have no provider usage and add nothing. Input usage
counts tokens processed on every provider request, so it can be much larger than
the context used by the next request. Cost is an estimate based on provider-reported usage and configured
catalog rates; the sidebar shows `$N/A` when Tau lacks complete pricing data.

The cache line separates the latest model request from the cumulative session.
Both rates are the share of prompt tokens the provider served from its cache
instead of processing again. The latest rate makes a cache miss immediately visible and,
after tool use, describes the most recent model continuation. The session rate
includes every request on the active branch, including the initial cold request.
A low latest rate usually means something early in the request changed, such as
a reloaded tool list or thinking level, or that a pause outlived the provider's
cache.
Tau hides both figures for providers that do not report cache usage.

The compact status block below the prompt shows the working directory and Git
branch on its first line, then `provider:model (thinking)` on the second with
`used/limit` right-aligned, where `used/limit` is provider-anchored active context. When
no valid provider usage exists yet, such as immediately after compaction, it shows
`?/limit` until a fresh response reports usage. Unlike cumulative usage, this
active count describes the system prompt, tools,
and active messages Tau expects to send on the next request. It can decrease
after compaction while cumulative usage continues to increase. The
working-directory name and model are emphasized while the parent path, Git
branch, and provider use the quieter metadata color.

The sidebar appears on the **right** by default. It can be moved to the **left**
or turned **off** entirely by setting `sidebar_position` in `~/.tau/tui.json` —
see [Configuration](/reference/configuration/#tui-settings).
Use `/sidebar` to toggle visibility during a session. This is temporary: it
preserves a configured left/right position, does not change `tui.json`, and is
forgotten when Tau restarts. A configured `off` sidebar can be shown temporarily
on the default right side.

## Herdr compatibility

In the prompt editor, Option/Alt+Left and Right move by word, including inside
Herdr, whether forwarded as Alt arrows or Kitty Alt+b/Alt+f. Alt+b/Alt+f also
move by word. Add Shift to arrows to select by word. No macOS Ctrl-arrow shortcut changes are
needed. Existing Ctrl-arrow and terminal Esc+b/Esc+f navigation still work.

When Tau detects that its TUI is running inside Herdr, it defaults Textual to
cell-coordinate mouse input and standard terminal resize signals. This avoids a
Herdr 0.9.0 interoperability bug that can collapse clicks, hover, selection, and
scrolling into the top-left corner of the pane. Other terminals keep Textual's
normal in-band resize and pixel-mouse behavior. An explicitly configured
`TEXTUAL_SMOOTH_SCROLL` environment variable takes precedence over Tau's
compatibility default.

## Next

- [Sessions](/guides/sessions/) — resume, branch, rename, export.
- [Providers & models](/guides/providers-and-models/) — switch and add models.
- [Managing context](/guides/context/) — compaction and thinking modes.
