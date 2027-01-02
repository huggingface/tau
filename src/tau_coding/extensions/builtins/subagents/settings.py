"""Settings for the built-in subagents extension.

Resolution order, later wins:

1. built-in defaults (on, depth 2, four at a time);
2. the ``subagents`` object in ``~/.tau/settings.json``;
3. the ``TAU_SUBAGENTS`` / ``TAU_SUBAGENTS_MAX_DEPTH`` environment variables,
   which the ``--no-subagents`` and ``--subagents-depth`` CLI flags set.

Headless clients can still change ``enabled`` and ``max_depth`` for one live
session with the ``set_subagents`` RPC command.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from json import JSONDecodeError, loads

from tau_agent.types import JSONValue
from tau_coding.paths import TauPaths

DEFAULT_MAX_DEPTH = 2
MAX_DEPTH_LIMIT = 3
DEFAULT_MAX_CONCURRENT = 4
MAX_CONCURRENT_LIMIT = 16

ENABLED_ENV = "TAU_SUBAGENTS"
MAX_DEPTH_ENV = "TAU_SUBAGENTS_MAX_DEPTH"

_FALSE = {"0", "false", "no", "off"}
_TRUE = {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class SubagentSettings:
    """Whether subagents are offered, and how deep and wide they may go.

    ``max_depth`` counts levels below the main agent: with 2, the main agent
    may start subagents and those may start their own, which cannot nest
    further.
    """

    enabled: bool = True
    max_depth: int = DEFAULT_MAX_DEPTH
    max_concurrent: int = DEFAULT_MAX_CONCURRENT

    def to_json(self) -> dict[str, JSONValue]:
        """Serialize to the wire shape used by RPC responses and events."""
        return {
            "enabled": self.enabled,
            "maxDepth": self.max_depth,
            "maxConcurrent": self.max_concurrent,
        }


def clamp_depth(value: int) -> int:
    """Clamp a requested depth to the supported 1..3 range."""
    return max(1, min(MAX_DEPTH_LIMIT, value))


def load_subagent_settings(
    paths: TauPaths,
    environment: Mapping[str, str],
) -> SubagentSettings:
    """Resolve settings from ``settings.json`` and the environment.

    Unknown or malformed values fall back to defaults instead of failing the
    session: subagents are an optional capability.
    """
    settings = SubagentSettings()
    path = paths.home / "settings.json"
    try:
        raw = loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, JSONDecodeError):
        raw = {}
    section = raw.get("subagents") if isinstance(raw, dict) else None
    if isinstance(section, dict):
        enabled = section.get("enabled")
        if isinstance(enabled, bool):
            settings = replace(settings, enabled=enabled)
        depth = section.get("maxDepth", section.get("max_depth"))
        if isinstance(depth, int) and not isinstance(depth, bool):
            settings = replace(settings, max_depth=clamp_depth(depth))
        concurrent = section.get("maxConcurrent", section.get("max_concurrent"))
        if isinstance(concurrent, int) and not isinstance(concurrent, bool):
            settings = replace(
                settings, max_concurrent=max(1, min(MAX_CONCURRENT_LIMIT, concurrent))
            )
    enabled_env = environment.get(ENABLED_ENV, "").strip().lower()
    if enabled_env in _FALSE:
        settings = replace(settings, enabled=False)
    elif enabled_env in _TRUE:
        settings = replace(settings, enabled=True)
    depth_env = environment.get(MAX_DEPTH_ENV, "").strip()
    if depth_env.isdigit():
        settings = replace(settings, max_depth=clamp_depth(int(depth_env)))
    return settings


__all__ = [
    "DEFAULT_MAX_CONCURRENT",
    "DEFAULT_MAX_DEPTH",
    "ENABLED_ENV",
    "MAX_DEPTH_ENV",
    "MAX_DEPTH_LIMIT",
    "SubagentSettings",
    "clamp_depth",
    "load_subagent_settings",
]
