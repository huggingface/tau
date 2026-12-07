# CLI append files in the sidebar

## What changed

The TUI sidebar's **Context** section now lists existing files supplied through
`--append-system-prompt` after project instruction files. These rows use the
existing clickable context-file editor. Literal append arguments create no row.

## Why

CLI append files contribute model instructions but were not visible among the
sidebar's editable context. Showing their source paths makes those inputs easier
to inspect and edit without changing prompt assembly.

## Design

The CLI keeps the resolved prompt text unchanged and separately records only the
file-backed arguments as absolute paths. TUI session configuration exposes those
paths as display metadata. They are combined with project instruction paths only
when rendering the Context section, so `/system`, prompt composition, resource
reload, and session history remain unchanged.

The sidebar still limits project-instruction rows to five, then lists every CLI
append file so each explicit file remains openable. Editing a CLI append file
affects a later Tau process because the CLI reads it at startup; `/reload` does
not reread it.

## Validation

Start Tau with mixed inputs:

```bash
tau --append-system-prompt ./team-rules.md \
  --append-system-prompt "Report risks first."
```

Confirm **Context** shows `team-rules.md` but no literal-text row, then click the
file row and verify the editor opens it. Restart Tau after saving to load the new
contents.
