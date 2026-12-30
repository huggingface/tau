# Startup release notes

Tau now stores structured release notes in `src/tau_coding/data/release-notes/releases.json`.

The same file is used by:

- the TUI startup notice shown after an upgrade
- the website release-notes page at `/releases/`
- package metadata tests that ensure the current package version has release notes

Tau records the last installed version seen at startup in `~/.tau/cache/release-notes-state.json`.

The first run only records the installed version. The TUI shows a notice once
when that version increases. To keep startup short even after skipped releases,
it shows only the first three items from the installed release, in the order
sections and items appear in the JSON file. Put the highlights first.

The notice always links to the [full changelog](https://twotimespi.dev/releases/).
If the file is missing or malformed, or no entry matches the installed version
under PEP 440, the notice shows just the version and link.

This keeps the reusable agent harness unchanged: release-note detection lives in `tau_coding.update_check`, and the TUI consumes the resulting startup notice as display state.

Test with:

```bash
uv run pytest tests/test_update_check.py tests/test_cli.py tests/test_tui_app.py
```
