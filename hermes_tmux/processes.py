"""Dedicated Processes view: collection, deterministic rendering, and safe TUI.

Primary data source is ``hermes ps --json``. When ``hermes ps`` is unavailable,
``collect_processes`` falls back to read-only inspection of ``processes.json``,
``spawn-ledger.json``, and ``gateway_state.json`` under ``HERMES_HOME``.

All lifecycle mutations (stop, restart, reap) are routed exclusively through
``hermes stop <id>``, ``hermes restart <id>``, and ``hermes reap [--apply]``
behind explicit ``y/N`` confirmation gates. This module never sends signals
directly to PIDs.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import labels

Runner = Callable[..., Any]

_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")

_UNHEALTHY_STATES = frozenset({
    "unhealthy", "degraded", "failed", "fail", "error", "errored",
    "critical", "down", "crashed", "dead", "killed",
})
_STOPPED_STATES = frozenset({"stopped", "exited", "done", "completed", "finished"})


# --------------------------------------------------------------------------- #
# CLI runner & normalization
# --------------------------------------------------------------------------- #

def _resolve_hermes_home(hermes_home: Optional[Path] = None) -> Path:
    if hermes_home is not None:
        return Path(hermes_home).expanduser()
    from .state import hermes_home as _state_home
    return _state_home()


def _resolve_hermes_bin(hermes_bin: Optional[str] = None) -> str:
    if hermes_bin:
        return hermes_bin
    env_bin = (os.environ.get("HERMES_BIN") or "").strip()
    if env_bin:
        return env_bin
    return shutil.which("hermes") or "hermes"


def _default_runner(
    argv: Sequence[str],
    env: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _invoke_runner(
    runner: Optional[Runner],
    argv: Sequence[str],
    env: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> Tuple[int, str, str]:
    fn = runner or _default_runner
    try:
        res = fn(list(argv), env=env, timeout=timeout)
    except TypeError:
        try:
            res = fn(list(argv), env=env)
        except TypeError:
            res = fn(list(argv))
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)

    if isinstance(res, tuple):
        if len(res) >= 3:
            return int(res[0]), str(res[1] or ""), str(res[2] or "")
        if len(res) == 2:
            return int(res[0]), str(res[1] or ""), ""
    rc = getattr(res, "returncode", 1)
    out = getattr(res, "stdout", "") or ""
    err = getattr(res, "stderr", "") or ""
    return int(rc), str(out), str(err)


def _as_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _as_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _as_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val)


def _normalize_process(raw: Dict[str, Any], default_host: str = "", default_home: str = "") -> Dict[str, Any]:
    pid = _as_int(raw.get("pid"))
    ppid = _as_int(raw.get("ppid"))
    pgid = _as_int(raw.get("pgid"))
    proc_id = _as_str(raw.get("id") or raw.get("process_id") or raw.get("worker_id") or raw.get("name"))
    if not proc_id:
        proc_id = f"pid-{pid}" if pid is not None else "unknown"

    resolved_rel = _as_str(raw.get("resolved_release") or raw.get("running_release") or raw.get("release"))
    installed_rel = _as_str(raw.get("installed_release"))
    if "release_drift" in raw and raw["release_drift"] is not None:
        release_drift = bool(raw["release_drift"])
    elif resolved_rel and installed_rel:
        release_drift = resolved_rel != installed_rel
    else:
        release_drift = False

    alive = bool(raw.get("alive", False))
    health = _as_str(raw.get("health") or raw.get("status") or ("healthy" if alive else "unknown"))
    descendants_raw = raw.get("descendants")
    descendants = [d for d in (_as_int(x) for x in descendants_raw) if d is not None] if isinstance(descendants_raw, list) else []
    restart_history = raw.get("restart_history") if isinstance(raw.get("restart_history"), list) else []

    return {
        "id": proc_id,
        "pid": pid,
        "ppid": ppid,
        "pgid": pgid,
        "host": _as_str(raw.get("host"), default_host),
        "profile": _as_str(raw.get("profile")),
        "hermes_home": _as_str(raw.get("hermes_home"), default_home),
        "session": _as_str(raw.get("session") or raw.get("session_id")),
        "worker": _as_str(raw.get("worker") or raw.get("worker_status")),
        "subsystem": _as_str(raw.get("subsystem"), "unknown"),
        "lifecycle_policy": _as_str(raw.get("lifecycle_policy") or raw.get("policy"), "unknown"),
        "ownership_mode": _as_str(raw.get("ownership_mode") or raw.get("ownership"), "unknown"),
        "alive": alive,
        "orphan": bool(raw.get("orphan", False)),
        "stale": bool(raw.get("stale", False)),
        "stale_reason": _as_str(raw.get("stale_reason")),
        "health": health,
        "failure_reason": _as_str(raw.get("failure_reason") or raw.get("error")),
        "cpu_percent": _as_float(raw.get("cpu_percent")),
        "rss_bytes": _as_int(raw.get("rss_bytes")),
        "uptime_s": _as_float(raw.get("uptime_s")),
        "resolved_release": resolved_rel,
        "installed_release": installed_rel,
        "release_drift": release_drift,
        "descendants": descendants,
        "restart_history": restart_history,
        "circuit_state": _as_str(raw.get("circuit_state")),
        "restart_budget_remaining": _as_int(raw.get("restart_budget_remaining")),
        "outcome_uncertain": bool(raw.get("outcome_uncertain", False)),
        "objective_status": _as_str(raw.get("objective_status")),
        "restart_eligible": bool(raw.get("restart_eligible", False)),
        "command": _as_str(raw.get("command")),
    }


def compute_summary(processes: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    total = len(processes)
    alive = sum(1 for p in processes if p.get("alive"))
    orphans = sum(1 for p in processes if p.get("orphan"))
    stale = sum(1 for p in processes if p.get("stale"))
    unhealthy = 0
    for p in processes:
        h = str(p.get("health") or "").strip().lower()
        if h in _UNHEALTHY_STATES or (not p.get("alive") and h not in _STOPPED_STATES):
            unhealthy += 1
    drift = sum(1 for p in processes if p.get("release_drift"))
    return {
        "total": total,
        "alive": alive,
        "orphans": orphans,
        "stale": stale,
        "unhealthy": unhealthy,
        "release_drift": drift,
    }


def _read_json_file(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _candidate_state_files(hh: Path, filename: str) -> List[Path]:
    return [
        hh / filename,
        hh / "state" / filename,
        hh / "cache" / filename,
        hh / "run" / filename,
    ]


def _extract_records_from_payload(payload: Any, default_subsystem: str = "") -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                rec = dict(item)
                if default_subsystem and not rec.get("subsystem"):
                    rec["subsystem"] = default_subsystem
                records.append(rec)
    elif isinstance(payload, dict):
        for key in ("processes", "entries", "spawns", "workers", "items"):
            val = payload.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        rec = dict(item)
                        if default_subsystem and not rec.get("subsystem"):
                            rec["subsystem"] = default_subsystem
                        records.append(rec)
                return records
        # Single gateway-style state dict or id-keyed map
        if any(k in payload for k in ("pid", "id", "status", "health", "command", "started_at")):
            rec = dict(payload)
            if default_subsystem and not rec.get("subsystem"):
                rec["subsystem"] = default_subsystem
            if not rec.get("id") and default_subsystem:
                rec["id"] = default_subsystem
            if "alive" not in rec:
                st = str(rec.get("health") or rec.get("status") or "").lower()
                rec["alive"] = st in ("running", "healthy", "ok", "alive", "up")
            records.append(rec)
        else:
            for k, val in payload.items():
                if isinstance(val, dict):
                    rec = dict(val)
                    rec.setdefault("id", str(k))
                    if default_subsystem and not rec.get("subsystem"):
                        rec["subsystem"] = default_subsystem
                    records.append(rec)
    return records


def _collect_fallback(hh: Path, reason: str = "") -> Dict[str, Any]:
    host = socket.gethostname()
    hh_str = str(hh)
    raw_records: List[Dict[str, Any]] = []
    sources_used: List[str] = []

    file_specs = (
        ("processes.json", ""),
        ("spawn-ledger.json", "spawn"),
        ("gateway_state.json", "gateway"),
    )
    for fname, default_sub in file_specs:
        for cand in _candidate_state_files(hh, fname):
            payload = _read_json_file(cand)
            if payload is not None:
                extracted = _extract_records_from_payload(payload, default_subsystem=default_sub)
                if extracted:
                    raw_records.extend(extracted)
                    sources_used.append(fname)
                break

    deduped: Dict[str, Dict[str, Any]] = {}
    for raw in raw_records:
        norm = _normalize_process(raw, default_host=host, default_home=hh_str)
        key = norm["id"]
        if key not in deduped:
            deduped[key] = norm
        else:
            # Merge missing fields without clobbering existing richer entries
            existing = deduped[key]
            for fld, val in norm.items():
                if existing.get(fld) in (None, "", False, []) and val not in (None, "", False, []):
                    existing[fld] = val

    processes = list(deduped.values())
    return {
        "generated_at": time.time(),
        "host": host,
        "hermes_home": hh_str,
        "summary": compute_summary(processes),
        "processes": processes,
        "fallback": True,
        "fallback_sources": sources_used,
        "fallback_reason": reason,
    }


def collect_processes(
    hermes_home: Optional[Path] = None,
    *,
    runner: Optional[Runner] = None,
    hermes_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """Collect process snapshot via ``hermes ps --json`` with read-only fallback."""
    hh = _resolve_hermes_home(hermes_home)
    binary = _resolve_hermes_bin(hermes_bin)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(hh)

    rc, stdout, stderr = _invoke_runner(runner, [binary, "ps", "--json"], env=env, timeout=10.0)
    if rc == 0 and stdout.strip():
        try:
            data = json.loads(stdout)
            if isinstance(data, dict) and isinstance(data.get("processes"), list):
                host = _as_str(data.get("host"), socket.gethostname())
                hh_str = _as_str(data.get("hermes_home"), str(hh))
                processes = [
                    _normalize_process(p, default_host=host, default_home=hh_str)
                    for p in data["processes"]
                    if isinstance(p, dict)
                ]
                summary = data.get("summary")
                if not isinstance(summary, dict):
                    summary = compute_summary(processes)
                else:
                    computed = compute_summary(processes)
                    summary = {k: int(summary.get(k, computed[k])) for k in computed}
                return {
                    "generated_at": _as_float(data.get("generated_at")) or time.time(),
                    "host": host,
                    "hermes_home": hh_str,
                    "summary": summary,
                    "processes": processes,
                }
        except (ValueError, TypeError):
            pass

    reason = (stderr or "").strip() or (f"hermes ps exited {rc}" if rc != 0 else "invalid json")
    return _collect_fallback(hh, reason=reason)


# --------------------------------------------------------------------------- #
# Tree ordering & formatting helpers
# --------------------------------------------------------------------------- #

def _filter_and_order(
    snapshot: Dict[str, Any],
    *,
    tree: bool = False,
    orphans_only: bool = False,
) -> List[Tuple[Dict[str, Any], str]]:
    """Return ``[(process_dict, tree_prefix), ...]`` in deterministic display order."""
    procs = [p for p in (snapshot.get("processes") or []) if isinstance(p, dict)]
    if orphans_only:
        procs = [p for p in procs if p.get("orphan")]

    if not tree:
        return [(p, "") for p in procs]

    by_pid: Dict[int, List[Dict[str, Any]]] = {}
    all_pids = set()
    for p in procs:
        pid = _as_int(p.get("pid"))
        if pid is not None:
            all_pids.add(pid)
            by_pid.setdefault(pid, []).append(p)

    children: Dict[int, List[Dict[str, Any]]] = {}
    attached_ids = set()
    for p in procs:
        pid = _as_int(p.get("pid"))
        ppid = _as_int(p.get("ppid"))
        if ppid is not None and ppid != pid and ppid in all_pids:
            children.setdefault(ppid, []).append(p)
            attached_ids.add(id(p))

    roots = [p for p in procs if id(p) not in attached_ids]
    ordered: List[Tuple[Dict[str, Any], str]] = []
    visited_pids = set()

    def _walk(node: Dict[str, Any], prefix: str, is_last: bool, is_root: bool) -> None:
        if is_root:
            node_prefix = ""
            child_base = ""
        else:
            node_prefix = prefix + ("└─ " if is_last else "├─ ")
            child_base = prefix + ("   " if is_last else "│  ")
        ordered.append((node, node_prefix))
        pid = _as_int(node.get("pid"))
        if pid is not None and pid not in visited_pids:
            visited_pids.add(pid)
            kids = children.get(pid, [])
            for idx, kid in enumerate(kids):
                _walk(kid, child_base, idx == len(kids) - 1, False)

    for r_idx, root in enumerate(roots):
        _walk(root, "", r_idx == len(roots) - 1, True)

    return ordered


def ordered_processes(
    snapshot: Dict[str, Any],
    *,
    tree: bool = False,
    orphans_only: bool = False,
) -> List[Dict[str, Any]]:
    return [p for p, _prefix in _filter_and_order(snapshot, tree=tree, orphans_only=orphans_only)]


def _fmt_uptime(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h{(total % 3600) // 60:02d}m"
    return f"{total // 86400}d{(total % 86400) // 3600:02d}h"


def _fmt_rss(rss_bytes: Optional[int]) -> str:
    if rss_bytes is None or rss_bytes < 0:
        return "-"
    if rss_bytes < 1024:
        return f"{rss_bytes}B"
    if rss_bytes < 1024 * 1024:
        return f"{rss_bytes // 1024}K"
    if rss_bytes < 1024 * 1024 * 1024:
        return f"{rss_bytes // (1024 * 1024)}M"
    return f"{rss_bytes / (1024 * 1024 * 1024):.1f}G"


def _fmt_cpu(cpu: Optional[float]) -> str:
    if cpu is None:
        return "-"
    return f"{cpu:.1f}%"


def _visible_len(text: str) -> int:
    return labels.cell_width(_SGR_RE.sub("", text))


def _clip_ansi(text: str, width: int) -> str:
    """Clip ``text`` (possibly containing SGR sequences) to ``width`` cells."""
    if width <= 0:
        return ""
    text = _CTRL_RE.sub(" ", text) if "\x1b[" not in text else text
    out: List[str] = []
    cols = 0
    i = 0
    n = len(text)
    has_sgr = False
    while i < n:
        if text[i] == "\x1b":
            m = _SGR_RE.match(text, i)
            if m:
                out.append(m.group(0))
                has_sgr = True
                i = m.end()
                continue
            i += 1
            continue
        ch = text[i]
        if ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F or ch in "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069":
            ch = " "
        cw = labels.cell_width(ch)
        if cols + cw > width:
            break
        out.append(ch)
        cols += cw
        i += 1
    res = "".join(out).rstrip()
    if has_sgr and not res.endswith("\033[0m"):
        res += "\033[0m"
    return res


def _sgr(text: str, code: str, colour: bool) -> str:
    if not colour or not text or not code:
        return text
    return f"\033[{code}m{text}\033[0m"


def _health_style(proc: Dict[str, Any], ascii_mode: bool) -> Tuple[str, str]:
    health = str(proc.get("health") or "").strip().lower()
    alive = bool(proc.get("alive"))
    if proc.get("orphan"):
        return ("!" if ascii_mode else "▲", "38;5;214")
    if health in _UNHEALTHY_STATES or not alive:
        return ("x" if ascii_mode else "✗", "38;5;203")
    if proc.get("stale") or proc.get("release_drift") or proc.get("outcome_uncertain"):
        return ("~" if ascii_mode else "◐", "38;5;214")
    return ("*" if ascii_mode else "●", "38;5;114")


# --------------------------------------------------------------------------- #
# Pure deterministic renderer
# --------------------------------------------------------------------------- #

def render_processes(
    snapshot: Dict[str, Any],
    width: int = 100,
    tree: bool = False,
    orphans_only: bool = False,
    selected_idx: int = 0,
    colour: bool = False,
    *,
    height: Optional[int] = None,
    ascii_mode: Optional[bool] = None,
    controls: bool = False,
    status_message: str = "",
    status_error: bool = False,
    confirm_prompt: str = "",
    inspect_text: str = "",
) -> str:
    """Render process snapshot deterministically within ``width`` columns."""
    w = max(20, int(width))
    use_ascii = labels.ascii_only() if ascii_mode is None else bool(ascii_mode)
    procs_ordered = _filter_and_order(snapshot, tree=tree, orphans_only=orphans_only)
    summary = snapshot.get("summary")
    if not isinstance(summary, dict):
        summary = compute_summary(snapshot.get("processes") or [])

    if procs_ordered:
        sel = max(0, min(int(selected_idx), len(procs_ordered) - 1))
    else:
        sel = -1

    lines: List[str] = []

    # Header
    host = _as_str(snapshot.get("host"), socket.gethostname())
    hh = _as_str(snapshot.get("hermes_home"), "")
    modes = []
    if tree:
        modes.append("TREE")
    if orphans_only:
        modes.append("ORPHANS")
    if snapshot.get("fallback"):
        modes.append("FALLBACK")
    mode_tag = (" [" + ",".join(modes) + "]") if modes else ""
    title = _sgr("HERMES PROCESSES", "1", colour)
    meta = f"  {host}" + (f"  {hh}" if hh else "") + mode_tag
    lines.append(_clip_ansi(title + _sgr(meta, "2", colour), w))

    # Summary bar
    sum_parts = [
        f"total:{summary.get('total', 0)}",
        _sgr(f"alive:{summary.get('alive', 0)}", "38;5;114", colour),
        _sgr(f"orphans:{summary.get('orphans', 0)}", "38;5;214" if summary.get("orphans") else "2", colour),
        _sgr(f"stale:{summary.get('stale', 0)}", "38;5;214" if summary.get("stale") else "2", colour),
        _sgr(f"unhealthy:{summary.get('unhealthy', 0)}", "38;5;203" if summary.get("unhealthy") else "2", colour),
        _sgr(f"drift:{summary.get('release_drift', 0)}", "38;5;214" if summary.get("release_drift") else "2", colour),
    ]
    lines.append(_clip_ansi("  ".join(sum_parts), w))
    lines.append(_clip_ansi(_sgr(("-" if use_ascii else "─") * min(w, 120), "2", colour), w))

    if inspect_text:
        lines.append(_clip_ansi(_sgr("INSPECT (Esc/i/q to close)", "1;38;5;117", colour), w))
        for raw_line in inspect_text.splitlines():
            lines.append(_clip_ansi("  " + labels.defuse(raw_line), w))
    elif not procs_ordered:
        empty_msg = "No orphan processes." if orphans_only else "No processes reported."
        lines.append(_clip_ansi("  " + _sgr(empty_msg, "2", colour), w))
    else:
        for idx, (proc, raw_prefix) in enumerate(procs_ordered):
            is_sel = idx == sel
            marker = (">" if use_ascii else "▶") if is_sel else " "
            prefix = raw_prefix
            if use_ascii and prefix:
                prefix = prefix.replace("└─ ", "\\- ").replace("├─ ", "|- ").replace("│  ", "|  ")

            glyph, g_code = _health_style(proc, use_ascii)
            pid = _as_int(proc.get("pid"))
            pid_s = f"pid:{pid}" if pid is not None else "pid:-"
            proc_id = _as_str(proc.get("id"), "-")
            subsys = _as_str(proc.get("subsystem"), "-")
            policy = _as_str(proc.get("lifecycle_policy"), "-")
            owner = _as_str(proc.get("ownership_mode"), "-")
            health = _as_str(proc.get("health"), "-")
            cpu_s = f"cpu:{_fmt_cpu(_as_float(proc.get('cpu_percent')))}"
            rss_s = f"rss:{_fmt_rss(_as_int(proc.get('rss_bytes')))}"
            up_s = f"up:{_fmt_uptime(_as_float(proc.get('uptime_s')))}"

            id_part = _sgr(proc_id, "1;7" if is_sel else "1", colour)
            line1 = (
                f"{marker} {prefix}{_sgr(glyph, g_code, colour)} {id_part}  "
                f"{pid_s}  {subsys}/{policy} ({owner})  "
                f"{_sgr(health, g_code, colour)}  {cpu_s} {rss_s} {up_s}"
            )
            lines.append(_clip_ansi(line1, w))

            # Detail line: worker/objective, circuit breaker, release drift, orphan/stale/failure
            details: List[str] = []
            worker = _as_str(proc.get("worker"))
            obj_st = _as_str(proc.get("objective_status"))
            if worker or obj_st:
                w_txt = f"worker:{worker or '-'}"
                if obj_st:
                    w_txt += f" obj:{obj_st}"
                if proc.get("outcome_uncertain"):
                    w_txt += " (uncertain)"
                details.append(w_txt)

            cb = _as_str(proc.get("circuit_state"))
            budget = _as_int(proc.get("restart_budget_remaining"))
            if cb or budget is not None:
                cb_txt = f"cb:{cb or '-'}"
                if budget is not None:
                    cb_txt += f" budget:{budget}"
                details.append(cb_txt)

            res_rel = _as_str(proc.get("resolved_release"))
            inst_rel = _as_str(proc.get("installed_release"))
            if proc.get("release_drift"):
                details.append(
                    _sgr(f"DRIFT run={res_rel or '?'} inst={inst_rel or '?'}", "38;5;214", colour)
                )
            elif res_rel or inst_rel:
                details.append(f"rel:{res_rel or inst_rel}")

            if proc.get("orphan"):
                details.append(_sgr("ORPHAN", "1;38;5;214", colour))
            if proc.get("stale"):
                sr = _as_str(proc.get("stale_reason"))
                details.append(_sgr(f"STALE({sr})" if sr else "STALE", "38;5;214", colour))
            fail_r = _as_str(proc.get("failure_reason"))
            if fail_r:
                details.append(_sgr(f"err:{fail_r}", "38;5;203", colour))

            if details:
                indent = "    " + (" " * labels.cell_width(prefix))
                indent_w = labels.cell_width(indent)
                cur_parts: List[str] = []
                cur_w = indent_w
                for item in details:
                    item_w = _visible_len(item)
                    sep_w = 2 if cur_parts else 0
                    if cur_parts and cur_w + sep_w + item_w > w:
                        joined = "  ".join(cur_parts)
                        line2 = indent + (_sgr(joined, "2", colour) if not colour else joined)
                        lines.append(_clip_ansi(line2, w))
                        cur_parts = [item]
                        cur_w = indent_w + item_w
                    else:
                        cur_parts.append(item)
                        cur_w += sep_w + item_w
                if cur_parts:
                    joined = "  ".join(cur_parts)
                    line2 = indent + (_sgr(joined, "2", colour) if not colour else joined)
                    lines.append(_clip_ansi(line2, w))

    # Footer / confirmation / status / controls
    footer: List[str] = []
    if confirm_prompt:
        footer.append(_clip_ansi(_sgr("CONFIRM: " + confirm_prompt, "1;38;5;214", colour), w))
    if status_message:
        st_code = "38;5;203" if status_error else "38;5;114"
        for sline in status_message.splitlines()[:4]:
            footer.append(_clip_ansi(_sgr(labels.defuse(sline), st_code, colour), w))
    if controls:
        ctrl_text = (
            "j/k:select  t:tree  o:orphans  r:refresh  "
            "i/Enter:inspect  s:stop  R:restart  x:reap  q:quit"
        )
        footer.append(_clip_ansi(_sgr(ctrl_text, "2", colour), w))

    if height is not None and height > 0:
        avail = max(1, height - len(footer))
        if len(lines) > avail:
            lines = lines[:avail]
        lines.extend(footer)
        if len(lines) > height:
            lines = lines[:height]
    else:
        lines.extend(footer)

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Safe lifecycle actions (all routed through hermes CLI)
# --------------------------------------------------------------------------- #

def run_hermes_action(
    action: str,
    target_id: Optional[str] = None,
    *,
    apply: bool = False,
    hermes_home: Optional[Path] = None,
    runner: Optional[Runner] = None,
    hermes_bin: Optional[str] = None,
) -> Tuple[bool, str]:
    """Execute ``hermes inspect|stop|restart|reap`` safely. Never signals PIDs directly."""
    hh = _resolve_hermes_home(hermes_home)
    binary = _resolve_hermes_bin(hermes_bin)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(hh)

    if action in ("inspect", "stop", "restart"):
        if not target_id:
            return False, f"no process id for {action}"
        argv = [binary, action, str(target_id)]
    elif action == "reap":
        argv = [binary, "reap", "--apply"] if apply else [binary, "reap"]
    else:
        return False, f"unsupported action: {action}"

    rc, stdout, stderr = _invoke_runner(runner, argv, env=env, timeout=15.0)
    output = (stdout or "").strip() or (stderr or "").strip()
    if rc == 0:
        return True, output or f"{action} ok"
    return False, output or f"{action} failed (exit {rc})"


# --------------------------------------------------------------------------- #
# Interactive TUI controller & loop
# --------------------------------------------------------------------------- #

class ProcessInputParser:
    """Case-preserving incremental parser for keys and arrow sequences."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        self._buf = ""
        self._esc_at = 0.0

    def feed(self, data: bytes) -> List[str]:
        now = time.monotonic()
        if self._buf == "\x1b" and (now - self._esc_at) > 0.05:
            self._buf = ""
            # Lone ESC timed out -> emit esc
            timed_out_esc = ["esc"]
        else:
            timed_out_esc = []

        if data:
            self._buf += self._decoder.decode(data, final=False)

        keys: List[str] = list(timed_out_esc)
        buf = self._buf
        i = 0
        n = len(buf)
        while i < n:
            ch = buf[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self._esc_at = now
                    break
                nxt = buf[i + 1]
                if nxt == "[":
                    j = i + 2
                    while j < n and not ("@" <= buf[j] <= "~"):
                        j += 1
                    if j >= n:
                        if n - i > 32:
                            i += 2
                            continue
                        break
                    body = buf[i + 2:j]
                    final = buf[j]
                    i = j + 1
                    if not body and final == "A":
                        keys.append("up")
                    elif not body and final == "B":
                        keys.append("down")
                    continue
                if nxt == "O":
                    if i + 2 >= n:
                        break
                    final = buf[i + 2]
                    i += 3
                    if final == "A":
                        keys.append("up")
                    elif final == "B":
                        keys.append("down")
                    continue
                i += 2
                continue
            if ch in ("\r", "\n"):
                if ch == "\r" and i + 1 < n and buf[i + 1] == "\n":
                    i += 1
                keys.append("enter")
                i += 1
                continue
            keys.append(ch)
            i += 1
        self._buf = buf[i:]
        return keys


class ProcessesController:
    """State machine for the interactive processes TUI."""

    def __init__(
        self,
        hermes_home: Optional[Path] = None,
        *,
        tree: bool = False,
        orphans_only: bool = False,
        runner: Optional[Runner] = None,
        hermes_bin: Optional[str] = None,
    ) -> None:
        self.hermes_home = hermes_home
        self.tree = bool(tree)
        self.orphans_only = bool(orphans_only)
        self.runner = runner
        self.hermes_bin = hermes_bin
        self.selected_idx = 0
        self.snapshot: Dict[str, Any] = {"processes": [], "summary": compute_summary([])}
        self.pending_confirm: Optional[Tuple[str, Optional[str], str]] = None
        self.inspect_text = ""
        self.status_message = ""
        self.status_error = False
        self.quit_requested = False

    def refresh(self) -> None:
        self.snapshot = collect_processes(
            self.hermes_home, runner=self.runner, hermes_bin=self.hermes_bin
        )
        self._clamp_selection()

    def visible_processes(self) -> List[Dict[str, Any]]:
        return ordered_processes(
            self.snapshot, tree=self.tree, orphans_only=self.orphans_only
        )

    def selected_process(self) -> Optional[Dict[str, Any]]:
        vis = self.visible_processes()
        if not vis:
            return None
        idx = max(0, min(self.selected_idx, len(vis) - 1))
        return vis[idx]

    def _clamp_selection(self) -> None:
        vis = self.visible_processes()
        if not vis:
            self.selected_idx = 0
        else:
            self.selected_idx = max(0, min(self.selected_idx, len(vis) - 1))

    def handle_key(self, key: str) -> None:
        if self.inspect_text:
            if key in ("esc", "q", "i", "enter"):
                self.inspect_text = ""
            return

        if self.pending_confirm is not None:
            action, target_id, _prompt = self.pending_confirm
            self.pending_confirm = None
            if key in ("y", "Y"):
                ok, msg = run_hermes_action(
                    action,
                    target_id,
                    apply=(action == "reap"),
                    hermes_home=self.hermes_home,
                    runner=self.runner,
                    hermes_bin=self.hermes_bin,
                )
                self.status_message = msg
                self.status_error = not ok
                self.refresh()
            else:
                self.status_message = f"Cancelled {action}"
                self.status_error = False
            return

        vis = self.visible_processes()
        if key in ("j", "down"):
            if vis:
                self.selected_idx = (self.selected_idx + 1) % len(vis)
            self.status_message = ""
        elif key in ("k", "up"):
            if vis:
                self.selected_idx = (self.selected_idx - 1) % len(vis)
            self.status_message = ""
        elif key == "t":
            self.tree = not self.tree
            self._clamp_selection()
        elif key == "o":
            self.orphans_only = not self.orphans_only
            self._clamp_selection()
        elif key == "r":
            self.refresh()
            self.status_message = "Refreshed"
            self.status_error = False
        elif key in ("i", "enter"):
            proc = self.selected_process()
            if proc is None:
                self.status_message = "No process selected"
                self.status_error = True
            else:
                ok, msg = run_hermes_action(
                    "inspect",
                    proc["id"],
                    hermes_home=self.hermes_home,
                    runner=self.runner,
                    hermes_bin=self.hermes_bin,
                )
                if ok:
                    self.inspect_text = msg
                    self.status_message = ""
                    self.status_error = False
                else:
                    self.status_message = msg
                    self.status_error = True
        elif key == "s":
            proc = self.selected_process()
            if proc is None:
                self.status_message = "No process selected"
                self.status_error = True
            else:
                pid = proc.get("pid")
                self.pending_confirm = (
                    "stop",
                    proc["id"],
                    f"Stop {proc['id']} (pid={pid}) via `hermes stop`? [y/N]",
                )
        elif key == "R":
            proc = self.selected_process()
            if proc is None:
                self.status_message = "No process selected"
                self.status_error = True
            else:
                pid = proc.get("pid")
                self.pending_confirm = (
                    "restart",
                    proc["id"],
                    f"Restart {proc['id']} (pid={pid}) via `hermes restart`? [y/N]",
                )
        elif key == "x":
            ok, dry_msg = run_hermes_action(
                "reap",
                apply=False,
                hermes_home=self.hermes_home,
                runner=self.runner,
                hermes_bin=self.hermes_bin,
            )
            self.status_message = f"Dry-run: {dry_msg}"
            self.status_error = not ok
            if ok:
                self.pending_confirm = (
                    "reap",
                    None,
                    "Apply reap (`hermes reap --apply`)? [y/N]",
                )
        elif key == "q":
            self.quit_requested = True

    def render(self, width: int = 100, height: Optional[int] = None, colour: bool = False) -> str:
        prompt = self.pending_confirm[2] if self.pending_confirm is not None else ""
        return render_processes(
            self.snapshot,
            width=width,
            tree=self.tree,
            orphans_only=self.orphans_only,
            selected_idx=self.selected_idx,
            colour=colour,
            height=height,
            controls=True,
            status_message=self.status_message,
            status_error=self.status_error,
            confirm_prompt=prompt,
            inspect_text=self.inspect_text,
        )


def _draw_frame(text: str, height: int) -> None:
    lines = text.splitlines()
    if len(lines) > height:
        lines = lines[:height]
    buf = ["\033[?25l\033[H"]
    for idx, line in enumerate(lines):
        buf.append(line)
        buf.append("\033[K")
        if idx < len(lines) - 1:
            buf.append("\r\n")
    buf.append("\033[J")
    try:
        sys.stdout.write("".join(buf))
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


VISIBLE_POLL_S = 2.0
PENDING_POLL_S = 0.5
HIDDEN_POLL_S = 10.0


def compute_poll_interval(
    ctrl: "ProcessesController",
    *,
    visible: bool = True,
    visible_s: float = VISIBLE_POLL_S,
    pending_s: float = PENDING_POLL_S,
    hidden_s: float = HIDDEN_POLL_S,
) -> float:
    """Adaptive polling interval:
    - Pending lifecycle action (confirmation / mutation): 500ms
    - Visible: 2s
    - Hidden: 10s
    """
    if ctrl.pending_confirm is not None:
        return pending_s
    if not visible:
        return hidden_s
    return visible_s


def _is_pane_visible(tmuxio_mod: Any, pane_id: str) -> bool:
    if not pane_id:
        return True
    try:
        res = tmuxio_mod._run(["display-message", "-p", "-t", pane_id, "#{window_active}"])
        if res.returncode == 0:
            return res.stdout.strip() == "1"
    except Exception:
        pass
    return True


def run_processes_view(
    hermes_home: Optional[Path] = None,
    *,
    tree: bool = False,
    orphans_only: bool = False,
    runner: Optional[Runner] = None,
    hermes_bin: Optional[str] = None,
    poll_s: float = VISIBLE_POLL_S,
) -> int:
    """Interactive TUI loop for ``hx:processes``."""
    import signal
    from . import tmuxio
    from .transcript import colour_enabled, interactive_tty, quiet_tty, read_stdin_nonblocking
    from .watch import WatchSet

    pane_id = os.environ.get("TMUX_PANE", "")
    ctrl = ProcessesController(
        hermes_home,
        tree=tree,
        orphans_only=orphans_only,
        runner=runner,
        hermes_bin=hermes_bin,
    )
    ctrl.refresh()

    watcher = WatchSet()
    stdin_fd: Optional[int] = None
    restore = lambda: None
    try:
        fd = sys.stdin.fileno()
        if os.isatty(fd):
            stdin_fd = fd
    except (OSError, ValueError, AttributeError):
        stdin_fd = None

    restore = interactive_tty(mouse=False) if stdin_fd is not None else quiet_tty()
    if stdin_fd is not None:
        watcher.watch_stdin(stdin_fd)
    watcher.wake_on_signal(signal.SIGWINCH)

    def _stop(*_args):
        raise KeyboardInterrupt

    for _sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(_sig, _stop)
        except (OSError, ValueError):
            pass

    parser = ProcessInputParser()
    last_refresh = time.monotonic()
    last_drawn: Optional[Tuple[str, int, int]] = None
    use_colour = colour_enabled()

    try:
        while not ctrl.quit_requested:
            if pane_id and not tmuxio.pane_exists(pane_id):
                return 0

            if pane_id:
                width, height = tmuxio.pane_size(pane_id)
            else:
                try:
                    ts = os.get_terminal_size(sys.stdout.fileno())
                    width, height = ts.columns, ts.lines
                except (OSError, ValueError, AttributeError):
                    width, height = 100, 30

            frame = ctrl.render(width=width, height=height, colour=use_colour)
            sig = (frame, width, height)
            if sig != last_drawn:
                _draw_frame(frame, height)
                last_drawn = sig

            now = time.monotonic()
            visible = _is_pane_visible(tmuxio, pane_id)
            cur_poll_s = compute_poll_interval(
                ctrl, visible=visible, visible_s=poll_s,
                pending_s=PENDING_POLL_S, hidden_s=HIDDEN_POLL_S,
            )
            wait_s = max(0.05, cur_poll_s - (now - last_refresh))
            watcher.wait(wait_s)

            if watcher.stdin_ready and stdin_fd is not None:
                raw_in, eof = read_stdin_nonblocking(stdin_fd)
                if eof:
                    watcher.unwatch_stdin()
                    stdin_fd = None
                for key in parser.feed(raw_in):
                    ctrl.handle_key(key)
                    if key == "r":
                        last_refresh = time.monotonic()
                    if ctrl.quit_requested:
                        break
            elif watcher.signal_woke:
                last_drawn = None
            elif time.monotonic() - last_refresh >= cur_poll_s:
                if ctrl.pending_confirm is None and not ctrl.inspect_text:
                    ctrl.refresh()
                last_refresh = time.monotonic()
    except KeyboardInterrupt:
        return 0
    finally:
        watcher.close()
        restore()
        try:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
    return 0
