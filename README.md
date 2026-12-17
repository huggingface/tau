> **The PyPI package `tau-ai` is deprecated.** Version 0.4.15 still works but
> is the final release under this name. Install [`tau` 0.5.0 or later](https://pypi.org/project/tau/)
> for future updates. Already using `tau-ai` from PyPI?
> [Remove it with your original installer](https://twotimespi.dev/quickstart/#moving-from-tau-ai)
> before installing `tau`.

<p align="center">
  <img src="docs/assets/tau-header.svg" alt="Tau — a Python coding-agent harness inspired by Pi" width="100%" />
</p>

<p align="center">
  <strong>A small, readable terminal coding agent — and a working example of how coding agents are built.</strong>
</p>

<p align="center">
  <a href="https://twotimespi.dev/">Documentation</a>
  ·
  <a href="https://twotimespi.dev/quickstart/">Quickstart</a>
  ·
  <a href="https://twotimespi.dev/internals/architecture/">Architecture</a>
  ·
  <a href="https://pypi.org/project/tau/">PyPI</a>
  ·
  <a href="https://github.com/huggingface/tau/issues/1">Roadmap</a>
</p>

<p align="center">
  <strong><a href="https://link.alejandro-ao.com/tau-discord">Join the Tau Discord community →</a></strong>
</p>

---

## What is Tau?

**Tau is a coding agent that lives in your terminal.** You type requests like
"explain this repo", "add tests", or "fix this stack trace"; Tau can read files,
edit code, run commands, and keep a durable session history while streaming what
it is doing.

Tau is also meant to be read. It is a teaching project for understanding the
shape of a coding-agent system without starting from a giant production
codebase.

```text
tau_coding  →  tau_agent  →  tau_ai
```

- `tau_ai` translates model providers into Tau's provider-neutral stream.
- `tau_agent` owns the portable brain: messages, tools, events, loop, harness,
  and session primitives.
- `tau_coding` wraps the brain as a real coding app: CLI, TUI, file/shell tools,
  provider config, project instructions, skills, and on-disk sessions.

The important boundary is:

```text
AgentHarness = reusable brain
CodingSession = coding-agent environment
TUI = one possible frontend
```

The core does not know about Textual, Rich, local config paths, slash commands,
or rendering. Frontends consume events.

## Install

### Fresh install

Tau requires Python 3.12 or newer. The recommended installers use
[`uv`](https://docs.astral.sh/uv/) and install it first when necessary.

macOS and Linux:

```bash
curl -LsSf https://twotimespi.dev/install.sh | sh
```

Windows PowerShell:

```powershell
irm https://twotimespi.dev/install.ps1 | iex
```

The installers do not use `sudo`. They announce before installing `uv`, install
Tau in an isolated tool environment, verify `tau --version`, and report if a
shell restart is needed. You can [inspect the shell installer](https://twotimespi.dev/install.sh)
or [PowerShell installer](https://twotimespi.dev/install.ps1) before running it.

Already have a package manager? Install Tau directly:

```bash
uv tool install "tau>=0.5.0"
# or
pipx install "tau>=0.5.0"
# or
python -m pip install "tau>=0.5.0"
```

Then check it worked:

```bash
tau --version
```

The name on [conda-forge](https://conda-forge.org) is **still `tau-ai`**.
Conda and [Pixi](https://pixi.prefix.dev/latest/#installation) users don't need
to migrate:

```bash
pixi global install tau-ai
```

### Moving from tau-ai on PyPI

In 0.4.15, `tau update` prints migration instructions for your installer. It
never runs an upgrade or changes packages. `tau update --models` still
refreshes only the model catalog.

Both packages install Python modules to the same paths and provide the `tau`
command. **Uninstall `tau-ai` first** rather than installing both or using
`--force`. Use your original installer and environment. If you used the
website installer, follow the uv tool row.

| Installer | 1. Remove the old package | 2. Install the new package |
| --- | --- | --- |
| uv tool | `uv tool uninstall tau-ai` | `uv tool install "tau>=0.5.0"` |
| pipx | `pipx uninstall tau-ai` | `pipx install "tau>=0.5.0"` |
| pip | `python -m pip uninstall tau-ai` | `python -m pip install "tau>=0.5.0"` |
| uv pip | `uv pip uninstall tau-ai` | `uv pip install "tau>=0.5.0"` |

Run `tau --version` to confirm 0.5.0 or later. Keep using the `tau` command
and the same Python imports (`tau_ai`, `tau_agent`, `tau_coding`). Your
settings, extensions, and sessions stay in `~/.tau` (or `TAU_HOME`).

### Local development

```bash
git clone https://github.com/huggingface/tau.git
cd tau
uv sync --dev
uv run tau --version
```

To make the checkout-backed command available globally, install it as an
editable tool:

```bash
uv tool install --editable --force .
```

Run that command again after `git pull`. Editable installs expose source-code
changes immediately, but the tool environment's package metadata, dependencies,
and entry points are only refreshed when uv reinstalls the tool. Without the
refresh, `tau --version` can still show the version from the previous install.

## Quickstart

Run Tau from the project you want it to work on:

```bash
cd my-project
tau
```

Then type a request and press **Enter**:

```text
explain what this project does
```

One-shot print mode is useful for scripts and quick prompts:

```bash
tau -p "summarize the architecture"
tau --cwd /path/to/project -p "find the CLI entry point"
```

Tau needs a model provider. Start Tau and connect one with `/login`:

```bash
tau
```

```text
/login
/login openai
/login openai-codex
/model
```

Tau ships with support for OpenAI, Anthropic, OpenAI Codex subscription auth,
OpenRouter, Hugging Face, and custom OpenAI-compatible endpoints, including local
models. See the [providers guide](https://twotimespi.dev/guides/providers-and-models/).

The built-in catalog lives in `src/tau_coding/data/catalog.toml`; add your own
providers and models by dropping a `~/.tau/catalog.toml` with the same schema —
no code changes required.

## What Tau can do

- Interactive Textual TUI and non-interactive print mode.
- Built-in coding tools: `read`, `write`, `edit`, and `bash`.
- Durable JSONL sessions under `~/.tau/sessions/` with resume and branching.
- Slash commands for login, model selection, sessions, compaction, export, theme,
  and more.
- Project instructions from `AGENTS.md`, `.tau/`, and `.agents/` resources.
- User skills, prompt templates, and custom TUI themes.
- Context accounting, manual compaction, and optional automatic compaction.
- Provider-neutral event rendering for Rich, plain text, JSON, transcripts, and
  custom frontends.

## Philosophy

Tau follows a few rules:

- **Small layers beat magic.** Each package has one job and can be read alone.
- **Events are the contract.** Providers, renderers, the TUI, and custom
  frontends meet at a typed event stream.
- **The core stays portable.** The reusable harness does not depend on the CLI,
  Textual, Rich, or Tau's file layout.
- **Tools are ordinary typed functions.** A tool is a schema plus an async
  executor returning a structured result.
- **Sessions are durable and inspectable.** History is append-only JSONL; active
  context can be compacted without rewriting the record.
- **Documentation follows implementation.** The public docs explain the result;
  `dev-notes/` preserves the phase-by-phase build journal.

## Use Tau as a library

```python
from tau_agent import AgentHarness, AgentHarnessConfig

harness = AgentHarness(
    AgentHarnessConfig(
        provider=provider,
        model="my-model",
        system="You are a helpful coding agent.",
        tools=tools,
    )
)

async for event in harness.prompt("Explain this package"):
    print(event)
```

Because the harness emits events instead of rendering UI directly, the same core
can drive the built-in TUI, print mode, or a frontend you build yourself.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for project philosophy, layer boundaries, testing expectations, and pull request guidelines.

```bash
uv sync --dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

Run Tau from the checkout:

```bash
uv run tau
uv run tau -p "explain this repo"
```

Run the Astro documentation site (Node 22.12+):

```bash
cd website
npm ci
npm run dev
```

Open <http://localhost:4321/>. Build with `npm run build`, then
`npm run preview` to test Pagefind search. Run `npm run check`,
`npm run format:check`, and `npm test` (after building) for website checks.

## Documentation

User docs are published at <https://twotimespi.dev/> and live in
`website/content/`.

Useful entry points:

- [What is Tau?](https://twotimespi.dev/what-is-tau/)
- [Quickstart](https://twotimespi.dev/quickstart/)
- [Core concepts](https://twotimespi.dev/concepts/)
- [Architecture overview](https://twotimespi.dev/internals/architecture/)
- [The agent loop & events](https://twotimespi.dev/internals/agent-loop/)
- [CLI reference](https://twotimespi.dev/reference/cli/)

Tau is under active development. The implementation roadmap is tracked in
[GitHub issue #1](https://github.com/huggingface/tau/issues/1).

## License

Tau is released under the [MIT License](LICENSE).
