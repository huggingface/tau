"""Which extensions are turned off: `settings.json`, plus one run's flag.

The durable list lives in Tau home's ``settings.json``::

    { "extensions": { "disabled": ["llama.cpp", "my-extension"] } }

For one run, ``--enable-extension NAME`` takes names off that list and
``--disable-extension NAME`` adds names to it, through
``TAU_ENABLED_EXTENSIONS`` and ``TAU_DISABLED_EXTENSIONS`` (comma-separated),
so every run mode and any child process sees the same lists. A launcher such
as tlon uses the first to keep an extension on whatever the user's file says.
When both flags name an extension, it stays off. Names match built-in, user
and project extensions; an extension passed explicitly with ``-e`` always
loads.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path

from tau_coding.paths import TauPaths

DISABLED_ENV = "TAU_DISABLED_EXTENSIONS"
ENABLED_ENV = "TAU_ENABLED_EXTENSIONS"
_SECTION = "extensions"
_KEY = "disabled"


class ExtensionSettingsError(ValueError):
    """Raised when ``settings.json`` cannot be read or updated safely."""


def extension_settings_path(paths: TauPaths) -> Path:
    """Return the settings file that holds the disabled-extension list."""
    return paths.home / "settings.json"


def load_disabled_extensions(paths: TauPaths) -> frozenset[str]:
    """Return the names turned off in ``settings.json`` (empty when unset)."""
    data = _read(extension_settings_path(paths))
    return _disabled_from(data)


def disabled_from_environment(environment: Mapping[str, str]) -> frozenset[str]:
    """Return the names a ``--disable-extension`` flag turned off for this run."""
    return names_from_environment(environment, DISABLED_ENV)


def enabled_from_environment(environment: Mapping[str, str]) -> frozenset[str]:
    """Return the names an ``--enable-extension`` flag keeps on for this run."""
    return names_from_environment(environment, ENABLED_ENV) - disabled_from_environment(environment)


def names_from_environment(environment: Mapping[str, str], key: str) -> frozenset[str]:
    """Split one comma-separated extension list from the environment."""
    raw = environment.get(key, "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def disabled_extensions(
    paths: TauPaths, environment: Mapping[str, str]
) -> tuple[frozenset[str], str | None]:
    """Return every name turned off for this run, and a problem to report, if any.

    Startup and reload must not fail on a value this version cannot read (a
    newer Tau may write another shape to the shared file), so an unreadable
    list counts as empty and comes back as a warning. Saving stays strict.
    """
    flagged = disabled_from_environment(environment)
    kept_on = enabled_from_environment(environment)
    try:
        return (load_disabled_extensions(paths) - kept_on) | flagged, None
    except ExtensionSettingsError as exc:
        return flagged, f"{exc}; no extension is turned off by settings.json"


def save_disabled_extensions(paths: TauPaths, names: Iterable[str]) -> Path:
    """Write the disabled list, keeping every other setting as it was.

    The write is atomic and goes to the file a symlinked ``settings.json``
    points at, so a linked dotfile stays linked. An empty list removes the
    key (and the ``extensions`` object when nothing else is in it).
    """
    path = extension_settings_path(paths)
    data = _read(path)
    section = data.get(_SECTION)
    if section is None:
        section = {}
    elif not isinstance(section, dict):
        raise ExtensionSettingsError(f"`{_SECTION}` in {path} must be a JSON object")
    disabled = sorted({name.strip() for name in names if name.strip()})
    if disabled:
        section[_KEY] = disabled
    else:
        section.pop(_KEY, None)
    if section:
        data[_SECTION] = section
    else:
        data.pop(_SECTION, None)
    try:
        _write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    except OSError as exc:
        raise ExtensionSettingsError(f"Could not write {path}: {exc}") from exc
    return path


def _read(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExtensionSettingsError(f"Could not read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ExtensionSettingsError(f"{path} must hold a JSON object")
    return data


def _disabled_from(data: Mapping[str, object]) -> frozenset[str]:
    section = data.get(_SECTION)
    if section is None:
        return frozenset()
    if not isinstance(section, dict):
        raise ExtensionSettingsError(f"`{_SECTION}` in settings.json must be a JSON object")
    names = section.get(_KEY, [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ExtensionSettingsError(
            f"`{_SECTION}.{_KEY}` in settings.json must be a list of extension names"
        )
    return frozenset(name.strip() for name in names if name.strip())


def _write(path: Path, text: str) -> None:
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
    fd, raw = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=target.parent)
    temporary: Path | None = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        assert temporary is not None
        os.chmod(temporary, mode)
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()
