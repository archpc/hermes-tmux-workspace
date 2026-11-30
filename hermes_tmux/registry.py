"""Canonical application registry and local drop-in discovery for hermes-tmux.

Provides the single source of truth for ecosystem applications (`hermes`,
`agents`, `mail`, `processes`, `testbench`, `logs`, `tests`, `debug`, `rea`)
plus optional validated drop-in specs from ``<HERMES_HOME>/apps.d/*.json``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import env as _env
from .state import hermes_home

SCHEMA_VERSION = "1.0.0"
NAMESPACE = "hx"

VALID_MODES = frozenset({"standalone", "permanent", "on-demand"})
_APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Canonical order for auxiliary roles exposed as ``hermes-tmux <role>`` subcommands.
_CANONICAL_AUX_ORDER: Tuple[str, ...] = (
    "logs",
    "tests",
    "debug",
    "rea",
    "mail",
    "testbench",
    "processes",
)

#: Built-in fallback registry matching ``contracts/apps-registry.v1.json``.
BUILTIN_REGISTRY: Dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "namespace": NAMESPACE,
    "applications": [
        {
            "id": "hermes",
            "name": "Hermes Agent",
            "window": "Hermes",
            "cli_subcommand": None,
            "executable": "hermes",
            "launch_command": "hermes",
            "mode": "standalone",
            "aux_role": False,
            "summary": "Interactive Hermes Agent session in a user-owned tmux window.",
            "requirements": ["hermes"],
            "help": "Launch with `hermes-tmux launch hermes` or run `hermes` directly.",
        },
        {
            "id": "agents",
            "name": "Agents Overview",
            "window": "agents",
            "cli_subcommand": "up",
            "executable": "hermes-tmux",
            "launch_command": "hermes-tmux up",
            "mode": "permanent",
            "aux_role": False,
            "summary": "Live subagent delegation overview and workspace coordinator.",
            "requirements": ["tmux", "python3"],
            "help": "Build or focus with `hermes-tmux up` or `hermes-tmux launch agents`.",
        },
        {
            "id": "mail",
            "name": "Hermes Mail",
            "window": "hx:mail",
            "cli_subcommand": "mail",
            "executable": "hxmail",
            "launch_command": "hxmail",
            "mode": "permanent",
            "aux_role": True,
            "summary": "Permanent Hermes Mail inbox and messaging TUI.",
            "requirements": ["hxmail"],
            "help": "Opened automatically by `hermes-tmux up`; focus with `hermes-tmux mail`.",
        },
        {
            "id": "processes",
            "name": "Hermes Processes",
            "window": "hx:processes",
            "cli_subcommand": "processes",
            "executable": "hermes-tmux",
            "launch_command": "hermes-tmux processes --tui",
            "mode": "permanent",
            "aux_role": True,
            "summary": "Live Hermes process tree, health, orphans, and release drift TUI.",
            "requirements": ["tmux", "python3"],
            "help": "Opened automatically by `hermes-tmux up`; inspect CLI via `hermes-tmux processes --once`.",
        },
        {
            "id": "testbench",
            "name": "Hermes TestBench",
            "window": "hx:testbench",
            "cli_subcommand": "testbench",
            "executable": "testbench",
            "launch_command": "testbench tui",
            "mode": "on-demand",
            "aux_role": True,
            "summary": "On-demand TestBench TUI for inspecting test suites and runs.",
            "requirements": ["testbench"],
            "help": "Open on demand with `hermes-tmux testbench` or `hermes-tmux launch testbench`.",
        },
        {
            "id": "logs",
            "name": "Agent Logs",
            "window": "hx:logs",
            "cli_subcommand": "logs",
            "executable": "tail",
            "launch_command": "hermes-tmux logs",
            "mode": "on-demand",
            "aux_role": True,
            "summary": "Live tail of the active Hermes agent log.",
            "requirements": ["tail"],
            "help": "Open on demand with `hermes-tmux logs`.",
        },
        {
            "id": "tests",
            "name": "Workspace Tests",
            "window": "hx:tests",
            "cli_subcommand": "tests",
            "executable": "hermes-tmux",
            "launch_command": "hermes-tmux tests",
            "mode": "on-demand",
            "aux_role": True,
            "summary": "View last recorded workspace test run or execute `--run`.",
            "requirements": ["python3"],
            "help": "Open with `hermes-tmux tests` or run suite with `hermes-tmux tests --run`.",
        },
        {
            "id": "debug",
            "name": "Workspace Debug",
            "window": "hx:debug",
            "cli_subcommand": "debug",
            "executable": "hermes-tmux",
            "launch_command": "hermes-tmux debug",
            "mode": "on-demand",
            "aux_role": True,
            "summary": "Inspect tmux session keys, window ownership, and watcher state.",
            "requirements": ["tmux", "python3"],
            "help": "Open on demand with `hermes-tmux debug`.",
        },
        {
            "id": "rea",
            "name": "REA Shell",
            "window": "hx:rea",
            "cli_subcommand": "rea",
            "executable": "rea",
            "launch_command": "hermes-tmux rea",
            "mode": "on-demand",
            "aux_role": True,
            "summary": "On-demand REA CLI status and interactive shell.",
            "requirements": ["rea"],
            "help": "Open on demand with `hermes-tmux rea`.",
        },
    ],
}


def contract_path() -> Path:
    """Return path to ``contracts/apps-registry.v1.json`` in the repository."""
    return _env.repo_root() / "contracts" / "apps-registry.v1.json"


def resolve_executable(executable: str) -> Optional[str]:
    """Resolve *executable* via ``PATH``, ``~/.local/bin``, or known tool paths."""
    name = (executable or "").strip()
    if not name:
        return None
    found = shutil.which(name)
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / name
    try:
        if local_bin.is_file() and os.access(str(local_bin), os.X_OK):
            return str(local_bin)
    except OSError:
        return None
    if name == "rea":
        rea_mjs = hermes_home() / "tools" / "rea" / "scripts" / "rea.mjs"
        try:
            if rea_mjs.is_file():
                return str(rea_mjs)
        except OSError:
            return None
    return None


def _validate_app_spec(raw: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Strictly validate one application entry. Returns ``(normalized, error)``."""
    if not isinstance(raw, dict):
        return None, "application entry must be a JSON object"

    app_id = raw.get("id")
    if not isinstance(app_id, str) or not _APP_ID_RE.match(app_id):
        return None, "invalid or missing 'id' (must match ^[a-z0-9][a-z0-9._-]{0,63}$)"

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, f"app {app_id!r}: missing or empty 'name'"

    window = raw.get("window")
    if not isinstance(window, str) or not window.strip():
        return None, f"app {app_id!r}: missing or empty 'window'"

    executable = raw.get("executable")
    if not isinstance(executable, str) or not executable.strip():
        return None, f"app {app_id!r}: missing or empty 'executable'"

    launch_command = raw.get("launch_command")
    if not isinstance(launch_command, str) or not launch_command.strip():
        return None, f"app {app_id!r}: missing or empty 'launch_command'"

    mode = raw.get("mode")
    if not isinstance(mode, str) or mode not in VALID_MODES:
        return None, f"app {app_id!r}: invalid 'mode' (expected one of {sorted(VALID_MODES)})"

    aux_role = raw.get("aux_role")
    if not isinstance(aux_role, bool):
        return None, f"app {app_id!r}: 'aux_role' must be a boolean"

    cli_subcommand = raw.get("cli_subcommand")
    if cli_subcommand is not None and (not isinstance(cli_subcommand, str) or not cli_subcommand.strip()):
        return None, f"app {app_id!r}: 'cli_subcommand' must be null or a non-empty string"

    summary = raw.get("summary", "")
    if not isinstance(summary, str):
        return None, f"app {app_id!r}: 'summary' must be a string"

    requirements = raw.get("requirements", [])
    if isinstance(requirements, list):
        if not all(isinstance(r, str) for r in requirements):
            return None, f"app {app_id!r}: 'requirements' list must contain strings"
        norm_req: Any = list(requirements)
    elif isinstance(requirements, dict):
        norm_req = {}
        for rk in ("binaries", "env", "platforms"):
            rv = requirements.get(rk, [])
            if not isinstance(rv, list) or not all(isinstance(x, str) for x in rv):
                return None, f"app {app_id!r}: 'requirements.{rk}' must be a list of strings"
            norm_req[rk] = list(rv)
    else:
        return None, f"app {app_id!r}: 'requirements' must be a list of strings or an object"

    help_text = raw.get("help", "")
    if not isinstance(help_text, str):
        return None, f"app {app_id!r}: 'help' must be a string"

    normalized = dict(raw)
    normalized["id"] = app_id
    normalized["name"] = name.strip()
    normalized["window"] = window.strip()
    normalized["cli_subcommand"] = cli_subcommand.strip() if isinstance(cli_subcommand, str) else None
    normalized["executable"] = executable.strip()
    normalized["launch_command"] = launch_command.strip()
    normalized["mode"] = mode
    normalized["aux_role"] = aux_role
    normalized["summary"] = summary
    normalized["requirements"] = norm_req
    normalized["help"] = help_text
    return normalized, None


def _load_canonical_registry() -> Tuple[Dict[str, Any], str]:
    """Load ``contracts/apps-registry.v1.json`` or fall back to ``BUILTIN_REGISTRY``."""
    path = contract_path()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and isinstance(data.get("schema_version"), str)
                and isinstance(data.get("namespace"), str)
                and isinstance(data.get("applications"), list)
            ):
                valid_apps: List[Dict[str, Any]] = []
                all_valid = True
                for item in data["applications"]:
                    norm, err = _validate_app_spec(item)
                    if err or norm is None:
                        all_valid = False
                        break
                    valid_apps.append(norm)
                if all_valid and valid_apps:
                    return {
                        "schema_version": data["schema_version"],
                        "namespace": data["namespace"],
                        "applications": valid_apps,
                    }, "contract"
    except (OSError, ValueError, TypeError):
        pass
    return copy.deepcopy(BUILTIN_REGISTRY), "builtin"


def _load_dropins(
    existing_ids: set,
    home: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Load and strictly validate ``<HERMES_HOME>/apps.d/*.json`` drop-in specs."""
    apps_dir = hermes_home(home) / "apps.d"
    if not apps_dir.is_dir():
        return [], []

    dropins: List[Dict[str, Any]] = []
    warnings: List[Dict[str, str]] = []
    seen_ids = set(existing_ids)

    try:
        candidates = sorted(p for p in apps_dir.iterdir() if p.is_file() and p.suffix == ".json")
    except OSError as exc:
        return [], [{"file": str(apps_dir), "error": str(exc)}]

    for path in candidates:
        try:
            raw_text = path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            warnings.append({"file": str(path), "error": f"malformed JSON: {exc}"})
            continue

        if isinstance(parsed, dict) and "applications" in parsed and "id" not in parsed:
            items = parsed.get("applications")
            if not isinstance(items, list):
                warnings.append({"file": str(path), "error": "'applications' must be a list"})
                continue
        elif isinstance(parsed, dict):
            items = [parsed]
        else:
            warnings.append({"file": str(path), "error": "drop-in root must be a JSON object"})
            continue

        for item in items:
            norm, err = _validate_app_spec(item)
            if err or norm is None:
                warnings.append({"file": str(path), "error": err or "invalid app spec"})
                continue
            if norm["id"] in seen_ids:
                warnings.append({"file": str(path), "error": f"duplicate app id {norm['id']!r}"})
                continue
            seen_ids.add(norm["id"])
            norm["source"] = "dropin"
            norm["source_file"] = str(path)
            dropins.append(norm)

    return dropins, warnings


def _enrich_app(app: Dict[str, Any], default_source: str) -> Dict[str, Any]:
    """Return a copy of *app* enriched with availability and CLI command metadata."""
    entry = dict(app)
    entry.setdefault("source", default_source)
    exe_path = resolve_executable(entry.get("executable", ""))
    entry["executable_path"] = exe_path
    entry["available"] = exe_path is not None
    subcmd = entry.get("cli_subcommand")
    entry["cli_command"] = f"hermes-tmux {subcmd}" if subcmd else entry.get("launch_command", "")
    return entry


def load_registry(
    *,
    home: Optional[Path] = None,
    include_dropins: bool = True,
) -> Dict[str, Any]:
    """Load canonical registry + optional validated ``apps.d`` drop-ins.

    Returns a dict with ``schema_version``, ``namespace``, ``applications``,
    and ``warnings`` (list of ``{"file", "error"}``).
    """
    base, source_kind = _load_canonical_registry()
    apps = [_enrich_app(app, source_kind) for app in base["applications"]]
    warnings: List[Dict[str, str]] = []

    if include_dropins:
        existing_ids = {app["id"] for app in apps}
        dropins, warnings = _load_dropins(existing_ids, home=home)
        apps.extend(_enrich_app(d, "dropin") for d in dropins)

    return {
        "schema_version": base["schema_version"],
        "namespace": base["namespace"],
        "applications": apps,
        "warnings": warnings,
    }


def aux_roles() -> Tuple[str, ...]:
    """Return canonical auxiliary role names in CLI registration order."""
    base, _ = _load_canonical_registry()
    aux_ids = [app["id"] for app in base["applications"] if app.get("aux_role") is True]
    order_index = {role: idx for idx, role in enumerate(_CANONICAL_AUX_ORDER)}
    ordered = sorted(aux_ids, key=lambda r: (order_index.get(r, len(_CANONICAL_AUX_ORDER)), r))
    return tuple(ordered)


def resolve_app(
    query: str,
    *,
    home: Optional[Path] = None,
    include_dropins: bool = True,
) -> Optional[Dict[str, Any]]:
    """Resolve an application by ``id`` or ``window`` name (e.g. ``mail`` or ``hx:mail``)."""
    target = (query or "").strip()
    if not target:
        return None
    reg = load_registry(home=home, include_dropins=include_dropins)
    apps = reg["applications"]
    for app in apps:
        if app["id"] == target or app["window"] == target:
            return app
    lowered = target.lower()
    for app in apps:
        if app["id"].lower() == lowered or app["window"].lower() == lowered:
            return app
    return None
