---
title: Quickstart
description: Install Tau, connect a model, and run your first coding session.
type: doc
---

This page takes you from nothing to your first Tau session. It should take a few
minutes.

## 1. Install Tau

Already using `tau-ai` from PyPI? [Migrate first](#moving-from-tau-ai).
For a fresh install, use `tau` 0.5.0 or later.

Tau is a Python tool requiring Python 3.12 or newer. Its installer uses
[`uv`](https://docs.astral.sh/uv/) to create an isolated environment and installs
`uv` first when it is not already available.

On macOS or Linux, run:

```bash
curl -LsSf https://twotimespi.dev/install.sh | sh
```

On Windows, run in PowerShell:

```powershell
irm https://twotimespi.dev/install.ps1 | iex
```

The installer announces before installing `uv`, never uses `sudo`, verifies the
installed `tau` command, and tells you if you need to restart your shell for a
`PATH` update. To review code before executing it, download and inspect
[`install.sh`](https://twotimespi.dev/install.sh) or
[`install.ps1`](https://twotimespi.dev/install.ps1) first.

Check it worked:

```bash
tau --version
```

> [!TIP] Already have a package manager?
> Install Tau directly with `uv tool install tau`, `pipx install tau`, or
> `python -m pip install tau`.

### Moving from tau-ai

`tau-ai` 0.4.15 is the final release under that name on PyPI. Its `tau update`
command prints instructions for your installer without changing any packages.
Both packages provide the `tau` command, so remove `tau-ai` first using the
original installer and environment. Don't use `--force`.

| Installer | Remove first | Then install |
| --- | --- | --- |
| uv tool (including the website installers) | `uv tool uninstall tau-ai` | `uv tool install tau` |
| pipx | `pipx uninstall tau-ai` | `pipx install tau` |
| pip | `python -m pip uninstall tau-ai` | `python -m pip install tau` |
| uv pip | `uv pip uninstall tau-ai` | `uv pip install tau` |

Check for 0.5.0 or later with `tau --version`. Python imports are unchanged;
settings, extensions, and sessions stay in `~/.tau` (or `TAU_HOME`). Conda and
Pixi users should keep using `tau-ai` from conda-forge.

## 2. Connect a model

Tau needs an AI model to talk to. A **provider** is the service that hosts the
model (OpenAI, Anthropic, …). Start Tau and use `/login` to connect one:

```bash
tau
```

Then run one of these inside Tau:

```text
/login              # choose a provider
/login openai       # save an OpenAI API key
/login openai-codex # authenticate a Codex/ChatGPT subscription
```

Tau ships with built-in entries for OpenAI, Anthropic, OpenAI Codex,
OpenRouter, and Hugging Face. See [Providers & models](/guides/providers-and-models/)
for switching models or adding a custom/local OpenAI-compatible endpoint.

## 3. Start a session

Run Tau from inside the project you want to work on:

```bash
cd my-project
tau
```

This opens the interactive terminal UI. Type a request and press **Enter**:

```text
explain what this project does
```

Tau streams its response, and when it needs to, it reads files and runs commands
to answer you. Try something that changes code:

```text
add a docstring to every function in src/utils.py
```

You'll see each tool call (read, edit, bash) as it happens.

> [!TIP] Useful first keys
> **Enter** submits · **Esc** cancels the current run · **Ctrl+K** opens the
> command palette · **Ctrl+D** quits. Full list in
> [Keyboard shortcuts](/reference/keybindings/).

## 4. Come back later

Tau saves every session. List them:

```bash
tau sessions
```

Resume the most recent one for this directory, or pick from a list:

```bash
tau --session <session-id>
```

…or open the picker inside the TUI with `/resume`. See
[Sessions](/guides/sessions/) for resuming, branching, and exporting.

## One-shot mode

Don't need the UI? Run a single prompt and get the result on stdout — handy for
scripts and pipes:

```bash
tau -p "summarize the changes in the last commit"
```

More in [Print mode & scripting](/guides/print-mode/).

## Where to go next

- **[Core concepts](/concepts/)** — understand what's actually happening.
- **[The interactive session](/guides/tui/)** — get fluent in the TUI.
- **[Providers & models](/guides/providers-and-models/)** — switch models,
  add providers, use local models.
