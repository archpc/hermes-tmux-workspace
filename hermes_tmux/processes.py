"""Dedicated Processes view: collection, deterministic rendering, and safe TUI.

Primary data source is ``hermes ps --json``. When ``hermes ps`` is unavailable,
``collect_processes`` falls back to read-only inspection of ``processes.json``,
``spawn-ledger.json``, and ``gateway_state.json`` under ``HERMES_HOME``.

Session titles are enriched via read-only SQLite lookups against
``<HERMES_HOME>/state.db`` (cached by ``(path, mtime_ns, size)``). Never
invents titles; leaves ``session_title`` empty when unverified.

All lifecycle mutations (stop, restart, reap) are routed exclusively through
``hermes stop <id>``, ``hermes restart <id>``, and ``hermes reap [--apply]``
behind explicit ``y/N`` confirmation gates. This module never sends signals
directly to PIDs.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import tui

Runner = Callable[..., Any]

_UNHEALTHY_STATES = frozenset({
    "unhealthy", "degraded", "failed", "fail", "error", "errored",
    "critical", "down", "crashed", "dead", "killed",
})
_STOPPED_STATES = frozenset({"stopped", "exited", "done", "completed", "finished", "success"})
_STARTING_STATES = frozenset({"starting", "start", "booting", "init"})
_DRAINING_STATES = frozenset({"draining", "drain", "stopping"})

# Cache keyed by str(db_path) -> (mtime_ns, size, {session_id: (title, source)})
_SESSION_TITLE_CACHE: Dict[str, Tuple[int, int, Dict[str, Tuple[str, str]]]] = {}

HELP_BINDINGS: Tuple[Tuple[str, str], ...] = (
    ("j / Down", "Select next process"),
    ("k / Up", "Select previous process"),
    ("g / G", "Jump to top / bottom"),
    ("Ctrl-d / Ctrl-u", "Page down / up (also PgDn/PgUp)"),
    ("/", "Live filter (Enter commit, Esc clear)"),
    ("t", "Toggle tree view"),
    ("o", "Toggle orphans-only filter"),
    ("e", "Toggle hide/show exited processes"),
    ("i / Enter", "Inspect selected process"),
    ("r", "Manual refresh"),
    ("s", "Stop process (with y/N confirm)"),
    ("R", "Restart process (with y/N confirm)"),
    ("x", "Reap orphans (dry-run then y/N apply)"),
    ("?", "Toggle this help overlay"),
    ("q", "Quit / close overlay"),
)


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


def _safe_str(val: Any, default: str = "") -> str:
    s = tui.draw_safe(val)
    return s if s else default


# --------------------------------------------------------------------------- #
# Read-only SQLite session title lookup (state.db)
# --------------------------------------------------------------------------- #

def lookup_session_titles(
    hermes_home: Path,
    session_ids: Sequence[str],
) -> Dict[str, Tuple[str, str]]:
    """Read-only lookup of verified session titles from ``<HERMES_HOME>/state.db``.

    Cached by ``(path, mtime_ns, size)``. Never invents titles; returns empty
    strings/dict when the DB is absent, locked, or missing the ``sessions`` table.
    """
    unique_ids = sorted({str(sid).strip() for sid in session_ids if sid and str(sid).strip()})
    if not unique_ids:
        return {}

    db_path = Path(hermes_home) / "state.db"
    try:
        st = db_path.stat()
    except OSError:
        return {}

    if not db_path.is_file():
        return {}

    wal_path = Path(str(db_path) + "-wal")
    try:
        wal_st = wal_path.stat()
        wal_sig = (wal_st.st_mtime_ns, wal_st.st_size)
    except OSError:
        wal_sig = (0, 0)
    sig = (st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1])

    cache_key = str(db_path)
    cached_entry = _SESSION_TITLE_CACHE.get(cache_key)
    if cached_entry is not None and cached_entry[0] == sig:
        cached_map = cached_entry[1]
    else:
        cached_map = {}

    missing = [sid for sid in unique_ids if sid not in cached_map]
    if missing:
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
        except (OSError, ValueError):
            uri = f"file:{db_path}?mode=ro"

        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=0.25)
            for idx in range(0, len(missing), 200):
                chunk = missing[idx : idx + 200]
                placeholders = ",".join("?" for _ in chunk)
                query = (
                    "SELECT id, title, title_source, display_name "
                    f"FROM sessions WHERE id IN ({placeholders})"
                )
                cur = conn.execute(query, chunk)
                found_in_chunk = set()
                for row in cur.fetchall():
                    sid = _as_str(row[0]).strip()
                    if not sid:
                        continue
                    found_in_chunk.add(sid)
                    title = _as_str(row[1]).strip()
                    title_source = _as_str(row[2]).strip()
                    display_name = _as_str(row[3]).strip()
                    if title:
                        cached_map[sid] = (title, title_source or "title")
                    elif display_name:
                        cached_map[sid] = (display_name, title_source or "display_name")
                    else:
                        cached_map[sid] = ("", "")
                for sid in chunk:
                    if sid not in found_in_chunk:
                        cached_map[sid] = ("", "")
            _SESSION_TITLE_CACHE[cache_key] = (sig, cached_map)
        except (sqlite3.Error, OSError, ValueError):
            return {
                sid: cached_map[sid]
                for sid in unique_ids
                if sid in cached_map and cached_map[sid][0]
            }
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    else:
        _SESSION_TITLE_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, cached_map)

    return {
        sid: cached_map[sid]
        for sid in unique_ids
        if sid in cached_map and cached_map[sid][0]
    }


def _enrich_session_titles(processes: List[Dict[str, Any]], hermes_home: Path) -> None:
    sids = [p.get("session", "") for p in processes if p.get("session")]
    if not sids:
        return
    titles = lookup_session_titles(hermes_home, sids)
    for proc in processes:
        sid = proc.get("session", "")
        if sid and sid in titles:
            title, source = titles[sid]
            proc["session_title"] = title
            proc["session_title_source"] = source
        else:
            proc["session_title"] = ""
            proc["session_title_source"] = ""


# --------------------------------------------------------------------------- #
# Normalization & semantic state resolution
# --------------------------------------------------------------------------- #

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
        "create_time": _as_float(raw.get("create_time")),
        "boot_start": _as_float(raw.get("boot_start")),
        "boot_id": _as_str(raw.get("boot_id")),
        "host": _as_str(raw.get("host"), default_host),
        "profile": _as_str(raw.get("profile")),
        "hermes_home": _as_str(raw.get("hermes_home"), default_home),
        "session": _as_str(raw.get("session") or raw.get("session_id")),
        "session_title": "",
        "session_title_source": "",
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


def _resolve_process_state(proc: Dict[str, Any]) -> tui.StateToken:
    """Resolve a normalized process record to its semantic ``StateToken``."""
    health = str(proc.get("health") or "").strip().lower()
    alive = bool(proc.get("alive"))

    if proc.get("orphan"):
        return tui.resolve_state("orphan")
    if health in _UNHEALTHY_STATES:
        return tui.resolve_state("unhealthy")
    if health in _STOPPED_STATES:
        return tui.resolve_state("exited")
    if health in _DRAINING_STATES:
        return tui.resolve_state("draining")
    if health in _STARTING_STATES:
        return tui.resolve_state("starting")
    if not alive:
        tok = tui.resolve_state(health)
        if tok.name != "unknown":
            return tok
        return tui.resolve_state("unknown")
    if proc.get("stale"):
        return tui.resolve_state("stale")
    tok = tui.resolve_state(health)
    if tok.name == "unknown" and alive:
        return tui.resolve_state("healthy")
    return tok


def compute_summary(processes: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    total = len(processes)
    alive = sum(1 for p in processes if p.get("alive"))
    orphans = sum(1 for p in processes if p.get("orphan"))
    stale = sum(1 for p in processes if p.get("stale"))
    unhealthy = 0
    exited = 0
    starting = 0
    draining = 0
    for p in processes:
        h = str(p.get("health") or "").strip().lower()
        tok = _resolve_process_state(p)
        if tok.name == "exited" or h in _STOPPED_STATES:
            exited += 1
        elif tok.name == "starting" or h in _STARTING_STATES:
            starting += 1
        elif tok.name == "draining" or h in _DRAINING_STATES:
            draining += 1
        elif h in _UNHEALTHY_STATES or (not p.get("alive") and h not in _STOPPED_STATES and h != "unknown"):
            unhealthy += 1
    drift = sum(1 for p in processes if p.get("release_drift"))
    return {
        "total": total,
        "alive": alive,
        "orphans": orphans,
        "stale": stale,
        "unhealthy": unhealthy,
        "release_drift": drift,
        "exited": exited,
        "starting": starting,
        "draining": draining,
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


def _is_synthetic_id(proc_id: str) -> bool:
    if not proc_id or proc_id in ("-", "unknown", "gateway", "spawn"):
        return True
    return proc_id.startswith("pid-")


def _merge_process_records(primary: Dict[str, Any], secondary: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``secondary`` into a copy of ``primary``, preferring canonical id and alive state."""
    p_syn = _is_synthetic_id(_as_str(primary.get("id")))
    s_syn = _is_synthetic_id(_as_str(secondary.get("id")))
    p_alive = bool(primary.get("alive"))
    s_alive = bool(secondary.get("alive"))

    if (p_syn and not s_syn) or (p_syn == s_syn and not p_alive and s_alive):
        base = dict(secondary)
        other = primary
    else:
        base = dict(primary)
        other = secondary

    for fld, val in other.items():
        cur = base.get(fld)
        if (cur is None or cur == "" or cur is False or cur == []) and not (
            val is None or val == "" or val is False or val == []
        ):
            base[fld] = val
    return base


def _can_merge_same_pid(a: Dict[str, Any], b: Dict[str, Any], *, aggressive_fallback: bool) -> bool:
    pid_a = _as_int(a.get("pid"))
    pid_b = _as_int(b.get("pid"))
    if pid_a is None or pid_b is None or pid_a != pid_b:
        return False

    ct_a = _as_float(a.get("create_time"))
    ct_b = _as_float(b.get("create_time"))
    if ct_a is not None and ct_b is not None and abs(ct_a - ct_b) > 1.0:
        return False

    bid_a = _as_str(a.get("boot_id")).strip()
    bid_b = _as_str(b.get("boot_id")).strip()
    if bid_a and bid_b and bid_a != bid_b:
        return False

    bs_a = _as_float(a.get("boot_start"))
    bs_b = _as_float(b.get("boot_start"))
    if bs_a is not None and bs_b is not None and abs(bs_a - bs_b) > 1.0:
        return False

    if ct_a is None or ct_b is None:
        cmd_a = _as_str(a.get("command")).strip()
        cmd_b = _as_str(b.get("command")).strip()
        if cmd_a and cmd_b and cmd_a != cmd_b:
            return False

    id_a = _as_str(a.get("id"))
    id_b = _as_str(b.get("id"))
    if _is_synthetic_id(id_a) or _is_synthetic_id(id_b):
        return True

    sub_a = _as_str(a.get("subsystem")).strip().lower()
    sub_b = _as_str(b.get("subsystem")).strip().lower()
    if sub_a == sub_b:
        return True
    if aggressive_fallback and (sub_a in ("", "unknown", "spawn") or sub_b in ("", "unknown", "spawn")):
        return True
    return False


def _deduplicate_processes(
    records: Sequence[Dict[str, Any]],
    *,
    aggressive_fallback: bool = False,
) -> List[Dict[str, Any]]:
    """Deduplicate normalized process records by id and (when appropriate) pid/incarnation."""
    out: List[Dict[str, Any]] = []
    by_id: Dict[str, int] = {}

    for rec in records:
        proc_id = _as_str(rec.get("id")).strip()
        if proc_id and not _is_synthetic_id(proc_id) and proc_id in by_id:
            idx = by_id[proc_id]
            out[idx] = _merge_process_records(out[idx], rec)
            continue

        merged_idx: Optional[int] = None
        for idx, existing in enumerate(out):
            if proc_id and proc_id == _as_str(existing.get("id")).strip():
                merged_idx = idx
                break
            if _can_merge_same_pid(existing, rec, aggressive_fallback=aggressive_fallback):
                merged_idx = idx
                break

        if merged_idx is not None:
            merged = _merge_process_records(out[merged_idx], rec)
            out[merged_idx] = merged
            new_id = _as_str(merged.get("id")).strip()
            if new_id and not _is_synthetic_id(new_id):
                by_id[new_id] = merged_idx
        else:
            idx = len(out)
            out.append(dict(rec))
            if proc_id and not _is_synthetic_id(proc_id):
                by_id[proc_id] = idx

    return out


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

    normalized = [_normalize_process(raw, default_host=host, default_home=hh_str) for raw in raw_records]
    processes = _deduplicate_processes(normalized, aggressive_fallback=True)
    _enrich_session_titles(processes, hh)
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


#: How stale an on-disk ledger may be and still answer a ROUTINE poll. The
#: ledgers are written by the processes they describe; one untouched for longer
#: than this is no longer evidence of anything, and the authoritative
#: ``hermes ps --json`` path is used instead.
LOCAL_LEDGER_MAX_AGE_S = 900.0


def _pid_alive(pid: Optional[int]) -> Optional[bool]:
    """Kernel liveness for ``pid``: True/False, None when it cannot be judged.

    ``os.kill(pid, 0)`` performs the permission and existence checks without
    delivering a signal — signal 0 is the portable Darwin/FreeBSD way to ask
    "does this pid exist". ``PermissionError`` means it exists and belongs to
    someone else.
    """
    if pid is None:
        return None
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _parse_ps_etime(raw: str) -> Optional[float]:
    """Parse POSIX ``ps -o etime=`` (``[[DD-]HH:]MM:SS``) into seconds."""
    text = raw.strip()
    if not text:
        return None
    days = 0
    if "-" in text:
        d_part, text = text.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            return None
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        hours, mins, secs = 0, nums[0], nums[1]
    elif len(nums) == 3:
        hours, mins, secs = nums
    else:
        return None
    return float(days * 86400 + hours * 3600 + mins * 60 + secs)


def _probe_pids_ps(pids: List[int]) -> Optional[Dict[int, Dict[str, Optional[float]]]]:
    """Batch-probe liveness, RSS, CPU%%, and uptime via one portable ``ps`` call.

    Returns ``{pid: {"rss_bytes", "cpu_percent", "uptime_s"}}`` for every live
    PID in ``pids``, or ``None`` if ``ps`` cannot be executed (caller falls back
    to ``_pid_alive``). Costs ~4 ms wall vs ~790 ms for ``hermes ps --json``.
    """
    unique = sorted({int(p) for p in pids if isinstance(p, int) and p > 0 and _pid_alive(p) is True})
    if not unique:
        return {}
    pid_arg = ",".join(str(p) for p in unique)
    try:
        proc = subprocess.run(
            ["ps", "-o", "pid=,rss=,pcpu=,etime=", "-p", pid_arg],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # ps exits 1 when none of the requested PIDs exist, with empty stdout.
    if proc.returncode not in (0, 1):
        return None
    if proc.returncode == 1 and proc.stderr.strip():
        return None
    stats: Dict[int, Dict[str, Optional[float]]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            rss_kb = int(parts[1])
            cpu_pct = float(parts[2])
        except ValueError:
            continue
        stats[pid] = {
            "rss_bytes": rss_kb * 1024,
            "cpu_percent": cpu_pct,
            "uptime_s": _parse_ps_etime(parts[3]),
        }
    return stats


def collect_local_processes(
    hermes_home: Optional[Path] = None,
    *,
    max_age_s: float = LOCAL_LEDGER_MAX_AGE_S,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Snapshot from the on-disk ledgers + batch ``ps`` liveness/stats, or None.

    Returns None (so the caller may spawn ``hermes ps --json``) when no ledger
    exists, none is readable, the newest is older than ``max_age_s``, or the
    ledgers parse to zero records. Real on-disk ledgers (``spawn-ledger.json``,
    ``gateway_state.json``) do not persist an ``alive`` field, so live PIDs are
    verified via a single portable ``ps`` batch (falling back to ``_pid_alive``)
    and marked ``alive=True`` with live RSS/CPU%%/uptime, while missing PIDs are
    marked ``alive=False, stale=True``.
    """
    hh = _resolve_hermes_home(hermes_home)
    newest = 0.0
    present = False
    readable = False
    for fname in ("processes.json", "spawn-ledger.json", "gateway_state.json"):
        for cand in _candidate_state_files(hh, fname):
            try:
                st = cand.stat()
            except OSError:
                continue
            present = True
            newest = max(newest, st.st_mtime)
            if _read_json_file(cand) is not None:
                readable = True
                break
    if not present or not readable:
        return None
    stamp = time.time() if now is None else float(now)
    if newest and (stamp - newest) > max_age_s:
        return None
    snapshot = _collect_fallback(hh, reason="")
    if not snapshot.get("processes") or not snapshot.get("fallback_sources"):
        return None
    pids = [p["pid"] for p in snapshot["processes"] if isinstance(p.get("pid"), int) and p["pid"] > 0]
    ps_stats = _probe_pids_ps(pids)
    for proc in snapshot["processes"]:
        pid = proc.get("pid")
        if ps_stats is not None and isinstance(pid, int) and pid > 0:
            info = ps_stats.get(pid)
            if info is not None:
                proc["alive"] = True
                if proc.get("health") in ("", "unknown"):
                    proc["health"] = "healthy"
                if info.get("rss_bytes") is not None:
                    proc["rss_bytes"] = int(info["rss_bytes"])
                if info.get("cpu_percent") is not None:
                    proc["cpu_percent"] = float(info["cpu_percent"])
                if info.get("uptime_s") is not None:
                    proc["uptime_s"] = float(info["uptime_s"])
            else:
                proc["alive"] = False
                proc["stale"] = True
                proc["stale_reason"] = proc.get("stale_reason") or "pid no longer exists"
        else:
            liveness = _pid_alive(pid)
            if liveness is True:
                proc["alive"] = True
                if proc.get("health") in ("", "unknown"):
                    proc["health"] = "healthy"
            elif liveness is False:
                proc["alive"] = False
                proc["stale"] = True
                proc["stale_reason"] = proc.get("stale_reason") or "pid no longer exists"
    snapshot["summary"] = compute_summary(snapshot["processes"])
    snapshot["fallback"] = False
    snapshot["local"] = True
    return snapshot


def collect_processes(
    hermes_home: Optional[Path] = None,
    *,
    runner: Optional[Runner] = None,
    hermes_bin: Optional[str] = None,
    prefer_local: bool = False,
) -> Dict[str, Any]:
    """Collect a process snapshot.

    Two modes, deliberately distinct:

    * **authoritative** (default, and what ``--once``/``--json`` and a manual
      ``r`` use): ``hermes ps --json`` — a whole second interpreter and a system
      process walk (measured 0.79 s / 1.1 CPU-s per call), which is the authority
      for live pid validation.
    * **routine** (``prefer_local=True``, the TUI's background poll): read the
      same on-disk ledgers the CLI reads, verify each pid with ``os.kill(pid, 0)``,
      and spawn nothing. Only falls through to ``hermes ps --json`` when the
      ledgers are absent, unreadable, or stale — the case where local data cannot
      answer the question at all.
    """
    if prefer_local:
        local = collect_local_processes(hermes_home)
        if local is not None:
            return local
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
                normalized = [
                    _normalize_process(p, default_host=host, default_home=hh_str)
                    for p in data["processes"]
                    if isinstance(p, dict)
                ]
                processes = _deduplicate_processes(normalized, aggressive_fallback=False)
                _enrich_session_titles(processes, hh)
                summary = compute_summary(processes)
                return {
                    "schema_version": "1.0.0",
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
# Filtering, tree ordering & formatting helpers
# --------------------------------------------------------------------------- #

def _matches_filter(proc: Dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    q = needle.strip().lower()
    if not q:
        return True
    tok = _resolve_process_state(proc)
    fields = (
        proc.get("id"),
        proc.get("pid"),
        proc.get("subsystem"),
        proc.get("health"),
        tok.name,
        tok.label,
        proc.get("ownership_mode"),
        proc.get("session"),
        proc.get("session_title"),
        proc.get("command"),
    )
    for val in fields:
        if val is not None and q in str(val).lower():
            return True
    return False


def _filter_and_order(
    snapshot: Dict[str, Any],
    *,
    tree: bool = False,
    orphans_only: bool = False,
    hide_exited: bool = False,
    filter_text: str = "",
    ascii_mode: bool = False,
) -> List[Tuple[Dict[str, Any], str]]:
    """Return ``[(process_dict, tree_prefix), ...]`` in deterministic display order."""
    procs = [p for p in (snapshot.get("processes") or []) if isinstance(p, dict)]
    if orphans_only:
        procs = [p for p in procs if p.get("orphan")]
    if hide_exited:
        procs = [p for p in procs if _resolve_process_state(p).name != "exited"]
    if filter_text:
        procs = [p for p in procs if _matches_filter(p, filter_text)]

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

    def _walk(node: Dict[str, Any], depth_is_last: List[bool]) -> None:
        node_prefix = tui.render_tree_prefix(depth_is_last, ascii_mode=ascii_mode)
        ordered.append((node, node_prefix))
        pid = _as_int(node.get("pid"))
        if pid is not None and pid not in visited_pids:
            visited_pids.add(pid)
            kids = children.get(pid, [])
            for idx, kid in enumerate(kids):
                _walk(kid, depth_is_last + [idx == len(kids) - 1])

    for root in roots:
        _walk(root, [])

    return ordered


def ordered_processes(
    snapshot: Dict[str, Any],
    *,
    tree: bool = False,
    orphans_only: bool = False,
    hide_exited: bool = False,
    filter_text: str = "",
) -> List[Dict[str, Any]]:
    return [
        p
        for p, _prefix in _filter_and_order(
            snapshot,
            tree=tree,
            orphans_only=orphans_only,
            hide_exited=hide_exited,
            filter_text=filter_text,
        )
    ]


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


# --------------------------------------------------------------------------- #
# Pure deterministic renderer (hermes_tmux.tui)
# --------------------------------------------------------------------------- #

def _build_inspector_fields(proc: Dict[str, Any], use_ascii: bool) -> List[Tuple[str, str]]:
    tok = _resolve_process_state(proc)
    health = _safe_str(proc.get("health"), "-")
    pid = _as_int(proc.get("pid"))
    ppid = _as_int(proc.get("ppid"))
    pgid = _as_int(proc.get("pgid"))
    pid_triple = f"{pid if pid is not None else '-'} / {ppid if ppid is not None else '-'} / {pgid if pgid is not None else '-'}"

    sid = _safe_str(proc.get("session"))
    stitle = _safe_str(proc.get("session_title"))
    if stitle and sid:
        session_val = f"{stitle} ({sid})"
    else:
        session_val = stitle or sid or "-"

    cpu_s = _fmt_cpu(_as_float(proc.get("cpu_percent")))
    rss_s = _fmt_rss(_as_int(proc.get("rss_bytes")))
    up_s = _fmt_uptime(_as_float(proc.get("uptime_s")))

    res_rel = _safe_str(proc.get("resolved_release"))
    inst_rel = _safe_str(proc.get("installed_release"))
    if proc.get("release_drift"):
        rel_val = f"DRIFT run={res_rel or '?'} inst={inst_rel or '?'}"
    else:
        rel_val = res_rel or inst_rel or "-"

    cb = _safe_str(proc.get("circuit_state"))
    budget = _as_int(proc.get("restart_budget_remaining"))
    if cb and budget is not None:
        cb_val = f"{cb} (budget: {budget})"
    elif cb:
        cb_val = cb
    elif budget is not None:
        cb_val = f"budget: {budget}"
    else:
        cb_val = "-"

    descendants = proc.get("descendants") or []
    desc_val = ", ".join(str(d) for d in descendants) if descendants else "-"

    fields: List[Tuple[str, str]] = [
        ("ID", _safe_str(proc.get("id"), "-")),
        ("State", f"{tok.glyph(use_ascii)} {tok.label.strip()} ({health})"),
        ("PID/PPID/PGID", pid_triple),
        ("Subsystem", _safe_str(proc.get("subsystem"), "-")),
        ("Ownership", _safe_str(proc.get("ownership_mode"), "-")),
        ("Policy", _safe_str(proc.get("lifecycle_policy"), "-")),
    ]
    profile = _safe_str(proc.get("profile"))
    if profile:
        fields.append(("Profile", profile))
    fields.extend([
        ("Session", session_val),
        ("CPU/RSS/Up", f"{cpu_s}  {rss_s}  {up_s}"),
        ("Release", rel_val),
        ("Circuit", cb_val),
        ("Descendants", desc_val),
    ])
    if proc.get("stale") or proc.get("stale_reason"):
        sr = _safe_str(proc.get("stale_reason"))
        fields.append(("Stale", sr or "yes"))
    fail_r = _safe_str(proc.get("failure_reason"))
    if fail_r:
        fields.append(("Failure", fail_r))
    cmd = _safe_str(proc.get("command"))
    if cmd:
        fields.append(("Command", tui.clip(cmd, 180)))
    return fields


def _short_release(rel: str) -> str:
    if not rel:
        return ""
    if "/" in rel:
        return rel.rstrip("/").rsplit("/", 1)[-1] or rel
    return rel


def _format_process_rows(
    proc: Dict[str, Any],
    prefix: str,
    *,
    width: int,
    is_sel: bool,
    colour: bool,
    use_ascii: bool,
    compact: bool,
) -> List[str]:
    pal = tui.PALETTE
    g = tui.glyphs(use_ascii)
    tok = _resolve_process_state(proc)

    if is_sel:
        lead = tui.sgr(g.cursor, fg=pal.blue, bold=True, enabled=colour) + " "
    else:
        lead = "  "
    glyph = tok.glyph(use_ascii)
    state_lbl = tok.label

    proc_id = _safe_str(proc.get("id"), "-")
    stitle = _safe_str(proc.get("session_title"))
    primary_name = stitle if stitle else proc_id

    pid = _as_int(proc.get("pid"))
    subsys = _safe_str(proc.get("subsystem"), "")
    owner = _safe_str(proc.get("ownership_mode"), "")
    policy = _safe_str(proc.get("lifecycle_policy"), "")

    glyph_styled = tui.sgr(glyph, fg=tok.color_index, enabled=colour)
    lbl_styled = tui.sgr(state_lbl, fg=tok.color_index, bold=is_sel, enabled=colour)
    name_styled = tui.sgr(primary_name, bold=True, enabled=colour)
    prefix_styled = tui.sgr(prefix, fg=pal.dim, enabled=colour) if prefix else ""

    left_head = f"{lead}{prefix_styled}{glyph_styled} {lbl_styled} {name_styled}"

    cpu_s = _fmt_cpu(_as_float(proc.get("cpu_percent")))
    rss_s = _fmt_rss(_as_int(proc.get("rss_bytes")))
    up_s = _fmt_uptime(_as_float(proc.get("uptime_s")))
    metric_parts = [m for m in (cpu_s, rss_s, up_s) if m != "-"]
    sep = f" {g.mid_dot} "

    if width < 60 or not metric_parts:
        line1 = tui.clip_ansi(left_head, width, ellipsis=g.ellipsis)
    else:
        metrics_str = sep.join(metric_parts)
        right_styled = tui.sgr(metrics_str, fg=pal.dim, enabled=colour)
        line1 = tui.lr_line(left_head, right_styled, width, min_gap=2, ellipsis=g.ellipsis)

    if is_sel:
        line1 = tui.apply_selected_bg(line1, width=width, color=colour, palette=pal)
        if not colour:
            line1 = line1.rstrip()

    out = [line1]
    if width < 60:
        return out

    # Line 2: quiet mid-dot-separated metadata, ALWAYS dim 244 when colour=True
    # (except semantic amber/red alert tokens).
    meta_items: List[Tuple[str, Optional[int], bool]] = []
    if subsys and subsys != "unknown":
        meta_items.append((subsys, pal.dim, False))
    if owner and owner != "unknown":
        meta_items.append((owner, pal.dim, False))
    elif policy and policy != "unknown":
        meta_items.append((policy, pal.dim, False))
    if pid is not None:
        meta_items.append((f"pid {pid}", pal.dim, False))
    if stitle and proc_id and proc_id != "-" and proc_id != stitle:
        meta_items.append((proc_id, pal.dim, False))

    worker = _safe_str(proc.get("worker"))
    obj_st = _safe_str(proc.get("objective_status"))
    if worker and worker not in ("idle", "running", "stopped"):
        w_txt = worker + (f" ({obj_st})" if obj_st else "")
        if proc.get("outcome_uncertain"):
            w_txt += " (uncertain)"
        meta_items.append((w_txt, pal.dim, False))
    elif proc.get("outcome_uncertain"):
        meta_items.append(("uncertain", pal.dim, False))

    res_rel = _short_release(_safe_str(proc.get("resolved_release")))
    inst_rel = _short_release(_safe_str(proc.get("installed_release")))
    if proc.get("release_drift"):
        rel_txt = f"DRIFT {res_rel or '?'}->{inst_rel or '?'}" if (res_rel or inst_rel) else "DRIFT"
        meta_items.append((rel_txt, pal.amber, False))
    elif res_rel or inst_rel:
        meta_items.append((res_rel or inst_rel, pal.dim, False))

    if proc.get("orphan"):
        meta_items.append(("ORPHAN", pal.amber, True))
    if proc.get("stale"):
        sr = _safe_str(proc.get("stale_reason"))
        meta_items.append((f"STALE({sr})" if sr else "STALE", pal.amber, False))
    fail_r = _safe_str(proc.get("failure_reason"))
    if fail_r:
        meta_items.append((f"FAIL({fail_r})", pal.red, False))

    if meta_items:
        indent = "    " + (" " * tui.cell_width(prefix))
        indent_w = tui.cell_width(indent)
        sep_w = tui.cell_width(sep)
        sep_styled = tui.sgr(sep, fg=pal.dim, enabled=colour)
        cur_segs: List[str] = []
        cur_w = indent_w
        for text, fg_col, is_bold in meta_items:
            styled_item = tui.sgr(text, fg=fg_col, bold=is_bold, enabled=colour)
            item_w = tui.cell_width(text)
            need_sep = sep_w if cur_segs else 0
            if cur_segs and cur_w + need_sep + item_w > width:
                line2 = indent + sep_styled.join(cur_segs)
                out.append(tui.clip_ansi(line2, width, ellipsis=g.ellipsis))
                cur_segs = [styled_item]
                cur_w = indent_w + item_w
            else:
                cur_segs.append(styled_item)
                cur_w += need_sep + item_w
        if cur_segs:
            line2 = indent + sep_styled.join(cur_segs)
            out.append(tui.clip_ansi(line2, width, ellipsis=g.ellipsis))

    return out


def _build_title_summary(summary: Dict[str, Any], *, mid_dot: str) -> str:
    sep = f" {mid_dot} "
    parts: List[str] = []
    alive = int(summary.get("alive", 0) or 0)
    starting = int(summary.get("starting", 0) or 0)
    draining = int(summary.get("draining", 0) or 0)
    orphans = int(summary.get("orphans", 0) or 0)
    stale = int(summary.get("stale", 0) or 0)
    unhealthy = int(summary.get("unhealthy", 0) or 0)
    drift = int(summary.get("release_drift", 0) or 0)
    exited = int(summary.get("exited", 0) or 0)

    if alive or not any((starting, draining, orphans, stale, unhealthy, drift, exited)):
        parts.append(f"{alive} running")
    if starting:
        parts.append(f"{starting} starting")
    if draining:
        parts.append(f"{draining} draining")
    if orphans:
        parts.append(f"{orphans} orphan" + ("s" if orphans != 1 else ""))
    if stale:
        parts.append(f"{stale} stale")
    if unhealthy:
        parts.append(f"{unhealthy} unhealthy")
    if drift:
        parts.append(f"{drift} drift")
    if exited:
        parts.append(f"{exited} exited")
    return sep.join(parts)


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
    inspect_offset: int = 0,
    hide_exited: bool = False,
    filter_text: str = "",
    filter_active: bool = False,
    help_open: bool = False,
    viewport: Optional[tui.ViewportState] = None,
) -> str:
    """Render process snapshot deterministically within ``width`` columns using ``hermes_tmux.tui``."""
    w = max(1, int(width))
    use_ascii = tui.ascii_enabled(ascii_mode=ascii_mode)
    pal = tui.PALETTE
    g = tui.glyphs(use_ascii)

    procs_ordered = _filter_and_order(
        snapshot,
        tree=tree,
        orphans_only=orphans_only,
        hide_exited=hide_exited,
        filter_text=filter_text,
        ascii_mode=use_ascii,
    )
    summary = compute_summary(snapshot.get("processes") or [])

    if procs_ordered:
        sel = max(0, min(int(selected_idx), len(procs_ordered) - 1))
    else:
        sel = -1

    # Band 1: Title bar (strictly 1 line)
    host = _safe_str(snapshot.get("host"), socket.gethostname())
    sub_parts: List[str] = [host] if host else []
    if tree:
        sub_parts.append("tree")
    if orphans_only:
        sub_parts.append("orphans")
    if hide_exited:
        sub_parts.append("no-exit")
    if filter_text:
        sub_parts.append(f"/{_safe_str(filter_text)}")
    if snapshot.get("fallback"):
        sub_parts.append("fallback")
    subtitle = f" {g.mid_dot} ".join(sub_parts)
    right_summary = _build_title_summary(summary, mid_dot=g.mid_dot)
    top_line = tui.title_bar(
        "HERMES PROCESSES",
        right_summary,
        subtitle=subtitle,
        width=w,
        color=colour,
        ascii_mode=use_ascii,
    )
    header_lines = [top_line]

    # Band 3 & 4: Reserved Footer (hints_bar + 1-line minibuffer/confirm/notice)
    hint_pairs = [
        ("j/k", "select"),
        ("/", "filter"),
        ("t", "tree"),
        ("o", "orphans"),
        ("e", "exited"),
        ("i", "inspect"),
        ("s", "stop"),
        ("R", "restart"),
        ("x", "reap"),
        ("?", "help"),
        ("q", "quit"),
    ]
    pos_str = f"{sel + 1}/{len(procs_ordered)}" if (procs_ordered and sel >= 0) else ""

    if confirm_prompt:
        minibuffer_line = tui.render_confirm_bar(
            confirm_prompt,
            width=w,
            yes_label="y",
            no_label="N",
            color=colour,
            ascii_mode=use_ascii,
        )
    elif filter_active or filter_text:
        minibuffer_line = tui.minibuffer_bar(
            "/",
            filter_text,
            width=w,
            color=colour,
            ascii_mode=use_ascii,
            cursor=filter_active,
        )
    elif status_message:
        safe_status = tui.draw_safe(status_message, multiline=True)
        first_line = (safe_status.splitlines() or [""])[0]
        kind = "error" if status_error else "success"
        icon = g.cross if status_error else g.check
        minibuffer_line = tui.render_notice(
            f"{icon} {first_line}",
            width=w,
            kind=kind,
            color=colour,
            ascii_mode=use_ascii,
        )
    else:
        minibuffer_line = ""

    if controls:
        hints_line = tui.hints_bar(
            hint_pairs,
            width=w,
            right=pos_str,
            clickable=False,
            color=colour,
            ascii_mode=use_ascii,
        )
        footer_lines = [hints_line, minibuffer_line]
    else:
        footer_lines = [minibuffer_line] if minibuffer_line else []

    # Compute body budget (h - 3 when controls=True)
    body_budget: Optional[int] = None
    if height is not None and height > 0:
        body_budget = max(1, int(height) - len(header_lines) - len(footer_lines))

    # Band 2: Body
    body_lines: List[str] = []
    if help_open:
        body_lines = tui.render_help_overlay(
            HELP_BINDINGS,
            width=w,
            height=body_budget,
            title="hx:processes Keybindings (Esc/q/? to close)",
            color=colour,
            ascii_mode=use_ascii,
        )
    elif inspect_text:
        inspect_header = [
            "",
            tui.sgr(
                "  INSPECT (Esc/i/q/Enter to close, j/k to scroll)",
                fg=pal.blue,
                bold=True,
                enabled=colour,
            ),
        ]
        sheet_lines = tui.render_prose_sheet(
            inspect_text.splitlines(),
            width=w,
            max_measure=90,
            color=colour,
            ascii_mode=use_ascii,
        )
        raw_inspect_lines = inspect_header + sheet_lines
        if body_budget is not None:
            start = max(0, min(int(inspect_offset), max(0, len(raw_inspect_lines) - body_budget)))
            body_lines = raw_inspect_lines[start : start + body_budget]
        else:
            body_lines = raw_inspect_lines
    elif not procs_ordered:
        empty_msg = "No matching processes." if filter_text else ("No orphan processes." if orphans_only else "No processes reported.")
        hint_msg = "Press Esc to clear filter." if filter_text else "Press r to refresh."
        body_lines = [""] + tui.render_empty_state(
            empty_msg,
            width=w,
            hint=hint_msg,
            color=colour,
            ascii_mode=use_ascii,
        )
    else:
        use_split = w >= 115
        if use_split:
            left_w = max(56, int(w * 0.56))
            right_w = max(32, w - left_w - 3)
        else:
            left_w = w
            right_w = 0

        sec_header = tui.section_header("PROCESSES", width=left_w, color=colour, ascii_mode=use_ascii)
        if body_budget is not None and body_budget <= 1:
            sec_lines: List[str] = []
        elif body_budget is not None and body_budget == 2:
            sec_lines = [sec_header]
        else:
            sec_lines = ["", sec_header]

        row_blocks: List[List[str]] = [
            _format_process_rows(
                proc,
                raw_prefix,
                width=left_w,
                is_sel=(idx == sel),
                colour=colour,
                use_ascii=use_ascii,
                compact=use_split,
            )
            for idx, (proc, raw_prefix) in enumerate(procs_ordered)
        ]

        if body_budget is not None:
            avail_h = max(1, body_budget - len(sec_lines))
            vp = viewport if viewport is not None else tui.ViewportState()
            vp.total = len(row_blocks)
            vp.selected = max(0, sel)
            offset = max(0, min(vp.offset, len(row_blocks) - 1))
            if vp.selected < offset:
                offset = vp.selected

            def _fit_end(start_i: int) -> int:
                used_h = 0
                i = start_i
                while i < len(row_blocks):
                    bh = len(row_blocks[i])
                    if i > start_i and used_h + bh > avail_h:
                        break
                    used_h += bh
                    i += 1
                    if used_h >= avail_h:
                        break
                return i

            end_idx = _fit_end(offset)
            while vp.selected >= end_idx and offset < vp.selected:
                offset += 1
                end_idx = _fit_end(offset)
            vp.offset = offset
            vp.height = max(1, end_idx - offset)
            start_idx = offset
        else:
            start_idx, end_idx = 0, len(row_blocks)

        left_lines: List[str] = list(sec_lines)
        for idx in range(start_idx, end_idx):
            left_lines.extend(row_blocks[idx])

        if use_split and sel >= 0:
            sel_proc = procs_ordered[sel][0]
            insp_fields = _build_inspector_fields(sel_proc, use_ascii)
            right_lines = [""] + tui.render_inspector(
                insp_fields,
                width=right_w,
                title=f"Inspector: {_safe_str(sel_proc.get('id'), '-')}",
                color=colour,
                ascii_mode=use_ascii,
            )
            sep_char = "|" if use_ascii else "│"
            body_lines = tui.split_columns(
                left_lines,
                right_lines,
                w,
                left_width=left_w,
                gap=2,
                sep=tui.sgr(sep_char, fg=pal.grey, enabled=colour),
                ascii_mode=use_ascii,
            )
        else:
            body_lines = left_lines

    target_h = int(height) if (height is not None and height > 0) else (
        len(header_lines) + len(body_lines) + len(footer_lines)
    )
    frame = tui.compose_frame(
        header_lines,
        body_lines,
        footer_lines,
        width=w,
        height=target_h,
        ascii_mode=use_ascii,
    )
    if not colour:
        return "\n".join(ln.rstrip() for ln in frame.split("\n"))
    return frame


# --------------------------------------------------------------------------- #
# Safe lifecycle actions (all routed through hermes CLI)
# --------------------------------------------------------------------------- #

def _incarnation_matches(
    expected: Dict[str, Any],
    actual: Dict[str, Any],
) -> Tuple[bool, str]:
    """Verify that ``actual`` is the same OS process incarnation as ``expected``."""
    exp_pid = _as_int(expected.get("pid"))
    act_pid = _as_int(actual.get("pid"))
    if exp_pid is not None and act_pid != exp_pid:
        return False, f"PID changed ({exp_pid} -> {act_pid})"

    exp_ct = _as_float(expected.get("create_time"))
    act_ct = _as_float(actual.get("create_time"))
    if (exp_ct is None) != (act_ct is None):
        return False, "create_time presence changed"
    if exp_ct is not None and act_ct is not None and abs(act_ct - exp_ct) > 1.0:
        return False, "create_time changed"

    exp_bid = _as_str(expected.get("boot_id")).strip()
    act_bid = _as_str(actual.get("boot_id")).strip()
    if (bool(exp_bid) != bool(act_bid)) or (exp_bid and act_bid and exp_bid != act_bid):
        return False, "boot_id changed"

    exp_bs = _as_float(expected.get("boot_start"))
    act_bs = _as_float(actual.get("boot_start"))
    if (exp_bs is None) != (act_bs is None):
        return False, "boot_start presence changed"
    if exp_bs is not None and act_bs is not None and abs(act_bs - exp_bs) > 1.0:
        return False, "boot_start changed"

    # When create_time is absent, guard against PID reuse via subsystem/command stability.
    if exp_ct is None:
        exp_sub = _as_str(expected.get("subsystem")).strip().lower()
        act_sub = _as_str(actual.get("subsystem")).strip().lower()
        if exp_sub and act_sub and exp_sub != act_sub:
            return False, f"subsystem changed without create_time ({exp_sub} -> {act_sub})"
        exp_cmd = _as_str(expected.get("command")).strip()
        act_cmd = _as_str(actual.get("command")).strip()
        if exp_cmd and act_cmd and exp_cmd != act_cmd:
            return False, "command changed without create_time"

    return True, ""


def run_hermes_action(
    action: str,
    target_id: Optional[str] = None,
    *,
    apply: bool = False,
    hermes_home: Optional[Path] = None,
    runner: Optional[Runner] = None,
    hermes_bin: Optional[str] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    expected_identity: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Execute ``hermes inspect|stop|restart|reap`` safely. Never signals PIDs directly."""
    hh = _resolve_hermes_home(hermes_home)
    binary = _resolve_hermes_bin(hermes_bin)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(hh)

    if action in ("stop", "restart"):
        clean_id = _as_str(target_id).strip()
        if not clean_id or _is_synthetic_id(clean_id):
            return False, f"unsafe or missing process id for {action}: {clean_id or 'empty'}"
        if snapshot is not None:
            all_procs = [p for p in (snapshot.get("processes") or []) if isinstance(p, dict)]
            matches = [p for p in all_procs if _as_str(p.get("id")).strip() == clean_id]
            proc = matches[0] if len(matches) == 1 else None
            if proc is None:
                return False, f"Ambiguous or missing process id {clean_id} ({len(matches)} matches); action disabled"
            ok_id, err_id = _validate_target_identity(proc, snapshot)
            if not ok_id:
                return False, err_id
            if expected_identity is not None:
                ok_inc, err_inc = _incarnation_matches(expected_identity, proc)
                if not ok_inc:
                    return False, f"Target {clean_id} incarnation mismatch ({err_inc}); cancelled {action}"
        argv = [binary, action, clean_id]
    elif action == "inspect":
        clean_id = _as_str(target_id).strip()
        if not clean_id:
            return False, "no process id for inspect"
        argv = [binary, action, clean_id]
    elif action == "reap":
        if snapshot is not None and snapshot.get("fallback"):
            return False, "Reap disabled in fallback mode (hermes ps unavailable)"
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
    """Case-preserving incremental parser wrapping ``hermes_tmux.tui.InputParser``."""

    def __init__(self) -> None:
        self._parser = tui.InputParser(mouse=True, esc_timeout_s=0.015)

    def feed(self, data: bytes) -> List[str]:
        out: List[str] = []
        for ev in self._parser.feed(data):
            if ev.key == "wheel_up":
                out.append("k")
            elif ev.key == "wheel_down":
                out.append("j")
            else:
                out.append(ev.key)
        return out

    def flush(self, *, force: bool = False) -> List[str]:
        return [ev.key for ev in self._parser.flush(force=force)]


def _process_identity_key(proc: Dict[str, Any]) -> Tuple[str, Optional[int], Optional[float]]:
    return (
        _as_str(proc.get("id")).strip(),
        _as_int(proc.get("pid")),
        _as_float(proc.get("create_time")),
    )


def _validate_target_identity(
    proc: Optional[Dict[str, Any]],
    snapshot: Dict[str, Any],
) -> Tuple[bool, str]:
    if proc is None:
        return False, "No process selected"
    if snapshot.get("fallback"):
        return False, "Actions disabled in fallback mode (hermes ps unavailable)"
    proc_id = _as_str(proc.get("id")).strip()
    if _is_synthetic_id(proc_id):
        return False, f"Unsafe target identity ({proc_id or 'missing'}); action disabled"
    all_procs = [p for p in (snapshot.get("processes") or []) if isinstance(p, dict)]
    matches = [p for p in all_procs if _as_str(p.get("id")).strip() == proc_id]
    if len(matches) != 1:
        return False, f"Ambiguous process id {proc_id} ({len(matches)} matches); action disabled"
    return True, ""


class ProcessesController:
    """State machine for the interactive processes TUI."""

    def __init__(
        self,
        hermes_home: Optional[Path] = None,
        *,
        tree: bool = False,
        orphans_only: bool = False,
        hide_exited: bool = False,
        runner: Optional[Runner] = None,
        hermes_bin: Optional[str] = None,
        task_runner: Optional[tui.BackgroundTaskRunner] = None,
    ) -> None:
        self.hermes_home = hermes_home
        self.tree = bool(tree)
        self.orphans_only = bool(orphans_only)
        self.hide_exited = bool(hide_exited)
        self.runner = runner
        self.hermes_bin = hermes_bin
        self.task_runner = task_runner
        self.viewport = tui.ViewportState()
        self.selected_idx = 0
        self.selected_key: Optional[Tuple[str, Optional[int], Optional[float]]] = None
        self.snapshot: Dict[str, Any] = {"processes": [], "summary": compute_summary([])}
        self._snapshot_gen: int = 0
        self._inventory_sig: Tuple[Tuple[Any, ...], ...] = ()
        self.pending_confirm: Optional[Tuple[str, Optional[str], str]] = None
        self._pending_confirm_meta: Optional[Dict[str, Any]] = None
        self._reap_preview_gen: Optional[int] = None
        self.inspect_text = ""
        self.inspect_offset = 0
        self.inspect_pending = False
        self.help_open = False
        self.filter_active = False
        self.filter_text = ""
        self.status_message = ""
        self.status_error = False
        self.quit_requested = False
        self._manual_refresh_pending = False

    @staticmethod
    def _compute_inventory_sig(snap: Dict[str, Any]) -> Tuple[Tuple[Any, ...], ...]:
        procs = [p for p in (snap.get("processes") or []) if isinstance(p, dict)]
        sig = [
            (
                _as_str(p.get("id")).strip(),
                _as_int(p.get("pid")),
                _as_float(p.get("create_time")),
                bool(p.get("alive")),
                bool(p.get("orphan")),
                bool(p.get("stale")),
            )
            for p in procs
        ]
        sig.sort(key=lambda item: (item[0], item[1] or 0, item[2] or 0.0))
        return tuple(sig)

    def _apply_snapshot(self, snap: Dict[str, Any]) -> None:
        self.snapshot = snap
        new_sig = self._compute_inventory_sig(snap)
        if new_sig != self._inventory_sig:
            self._inventory_sig = new_sig
            self._snapshot_gen += 1
        self._reconcile_selection()
        self._reconcile_pending_confirm()

    def refresh(self) -> None:
        snap = collect_processes(
            self.hermes_home, runner=self.runner, hermes_bin=self.hermes_bin
        )
        self._apply_snapshot(snap)

    def request_refresh(self, *, manual: bool = False, force: bool = False,
                        authoritative: Optional[bool] = None) -> bool:
        """Kick off a snapshot refresh; True when a task was actually submitted.

        ``manual`` is the reader pressing ``r``: that is the authoritative path
        (``hermes ps --json``) and it keeps the "Refreshing..." affordance.
        A routine background poll reads the on-disk ledgers in-process instead,
        which is the same data without a second interpreter per poll.

        ``force`` re-submits even when one is already in flight. It exists for
        the watchdog: a refresh slot whose task was lost (a thread that never
        reported) must not be able to block every later refresh through
        dedupe for the lifetime of the pane.

        ``authoritative`` overrides the mode. The one caller that needs it is
        the auto-refresh right after a mutation: the point of that refresh is to
        show the EFFECT of the action, so it must not be answered from a ledger
        the action has not updated yet.
        """
        if self.task_runner is None:
            self.refresh()
            if manual:
                self.status_message = "Refreshed"
                self.status_error = False
            return True
        if manual:
            self.status_message = "Refreshing..."
            self.status_error = False
        prefer_local = not (manual if authoritative is None else authoritative)
        gen = self.task_runner.submit(
            "refresh",
            lambda: collect_processes(
                self.hermes_home, runner=self.runner, hermes_bin=self.hermes_bin,
                prefer_local=prefer_local,
            ),
            kind="read",
            dedupe=True,
            replace=force,
        )
        if gen is not None:
            # Only a real submit arms the "Refreshing..." state. Arming it on a
            # deduped request left it set with no result coming, which pinned the
            # loop's fast interval forever.
            self._manual_refresh_pending = bool(manual)
        return gen is not None

    def refresh_in_flight(self) -> bool:
        """True while a background refresh task is outstanding."""
        if self.task_runner is None:
            return False
        return self.task_runner.in_flight("refresh")

    def has_pending_tasks(self) -> bool:
        if self.task_runner is None:
            return False
        return self.task_runner.in_flight()

    def has_pending_lifecycle(self) -> bool:
        """True while a READER ACTION is outstanding, not a routine read.

        This is what may pin the poll interval to ``PENDING_POLL_S``. A routine
        background refresh is excluded on purpose: counting it here made the
        loop re-interval to 0.5 s while its own dedupe blocked every new submit,
        which is a self-locking spin (the frozen-pane defect).
        """
        if self.pending_confirm is not None or self.inspect_pending:
            return True
        if self._manual_refresh_pending:
            return True
        if self.task_runner is None:
            return False
        return self.task_runner.mutation_in_flight()

    def apply_task_result(self, res: tui.TaskResult) -> bool:
        if res.slot == "refresh":
            was_manual = self._manual_refresh_pending
            self._manual_refresh_pending = False
            if res.ok:
                self._apply_snapshot(res.value)
                if was_manual:
                    self.status_message = "Refreshed"
                    self.status_error = False
            else:
                self.status_message = res.error or "Refresh failed"
                self.status_error = True
            return True

        if res.slot == "inspect":
            if not self.inspect_pending:
                return False
            self.inspect_pending = False
            if res.ok:
                ok, msg = res.value
                if ok:
                    self.inspect_text = msg
                    self.inspect_offset = 0
                    self.status_message = ""
                    self.status_error = False
                else:
                    self.inspect_text = ""
                    self.inspect_offset = 0
                    self.status_message = msg
                    self.status_error = True
            else:
                self.inspect_text = ""
                self.inspect_offset = 0
                self.status_message = res.error or "inspect failed"
                self.status_error = True
            return True

        if res.slot == "reap-preview":
            preview_gen = self._reap_preview_gen
            self._reap_preview_gen = None
            if preview_gen is not None and preview_gen != self._snapshot_gen:
                self.status_message = "Inventory changed during reap preview; press x again"
                self.status_error = True
                return True
            if res.ok:
                ok, dry_msg = res.value
                self.status_message = f"Dry-run: {dry_msg}"
                self.status_error = not ok
                if ok and self.pending_confirm is None:
                    self.pending_confirm = (
                        "reap",
                        None,
                        "Apply reap (`hermes reap --apply`)?",
                    )
                    self._pending_confirm_meta = {
                        "action": "reap",
                        "snapshot_gen": self._snapshot_gen,
                    }
            else:
                self.status_message = res.error or "reap preview failed"
                self.status_error = True
            return True

        if res.slot == "mutation":
            if res.ok:
                ok, msg = res.value
                self.status_message = msg
                self.status_error = not ok
            else:
                self.status_message = res.error or "Action failed"
                self.status_error = True
            # The action just changed reality: read it from the authority, not
            # from a ledger the action may not have rewritten yet.
            self.request_refresh(manual=False, authoritative=True)
            return True

        return False

    def poll_tasks(self) -> bool:
        if self.task_runner is None:
            return False
        changed = False
        for res in self.task_runner.drain():
            if self.apply_task_result(res):
                changed = True
        return changed

    def visible_processes(self) -> List[Dict[str, Any]]:
        return ordered_processes(
            self.snapshot,
            tree=self.tree,
            orphans_only=self.orphans_only,
            hide_exited=self.hide_exited,
            filter_text=self.filter_text,
        )

    def selected_process(self) -> Optional[Dict[str, Any]]:
        vis = self.visible_processes()
        if not vis:
            return None
        idx = max(0, min(self.selected_idx, len(vis) - 1))
        return vis[idx]

    def _find_by_id(self, proc_id: str) -> Optional[Dict[str, Any]]:
        matches = [
            p for p in (self.snapshot.get("processes") or [])
            if isinstance(p, dict) and _as_str(p.get("id")).strip() == proc_id
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def _reconcile_selection(self) -> None:
        vis = self.visible_processes()
        self.viewport.total = len(vis)
        if not vis:
            self.selected_idx = 0
            self.selected_key = None
            self.viewport.selected = 0
            self.viewport.offset = 0
            return

        matched_idx: Optional[int] = None
        if self.selected_key is not None:
            want_id, want_pid, want_ct = self.selected_key
            # 1. Exact incarnation match: (id, pid, create_time) or (id, pid)
            for idx, proc in enumerate(vis):
                pid, p_pid, p_ct = _process_identity_key(proc)
                if pid != want_id:
                    continue
                if want_pid is not None and p_pid != want_pid:
                    continue
                if want_ct is not None and p_ct is not None and abs(p_ct - want_ct) > 1.0:
                    continue
                matched_idx = idx
                break
            # 2. Unique id fallback (e.g. restarted process with new PID)
            if matched_idx is None and want_id and not _is_synthetic_id(want_id):
                id_matches = [idx for idx, proc in enumerate(vis) if _as_str(proc.get("id")).strip() == want_id]
                if len(id_matches) == 1:
                    matched_idx = id_matches[0]

        if matched_idx is not None:
            self.selected_idx = matched_idx
        else:
            prev_id = self.selected_key[0] if self.selected_key is not None else ""
            self.selected_idx = max(0, min(self.selected_idx, len(vis) - 1))
            if prev_id and not self.status_message:
                in_snapshot = any(
                    isinstance(p, dict) and _as_str(p.get("id")).strip() == prev_id
                    for p in (self.snapshot.get("processes") or [])
                )
                if not in_snapshot:
                    self.status_message = f"{prev_id} exited/removed; selection moved"
                    self.status_error = False

        self.selected_key = _process_identity_key(vis[self.selected_idx])
        self.viewport.selected = self.selected_idx
        self.viewport.scroll_into_view()

    def _clamp_selection(self) -> None:
        self._reconcile_selection()

    def _verify_pending_confirm(self, action: str, target_id: Optional[str]) -> Tuple[bool, str]:
        meta = self._pending_confirm_meta
        if action in ("stop", "restart"):
            if not target_id:
                return False, f"No target id for {action}"
            clean_id = _as_str(target_id).strip()
            proc = self._find_by_id(clean_id)
            ok, reason = _validate_target_identity(proc, self.snapshot)
            if not ok or proc is None:
                return False, reason
            if meta is not None and meta.get("action") == action and meta.get("id") == clean_id:
                ok_inc, err_inc = _incarnation_matches(meta, proc)
                if not ok_inc:
                    return False, f"Target {clean_id} {err_inc}; cancelled {action}"
            return True, ""
        if action == "reap":
            if self.snapshot.get("fallback"):
                return False, "Reap disabled in fallback mode (hermes ps unavailable)"
            if meta is not None and meta.get("action") == "reap" and meta.get("snapshot_gen") != self._snapshot_gen:
                return False, "Inventory changed since reap preview; press x again"
            return True, ""
        return False, f"Unsupported action: {action}"

    def _reconcile_pending_confirm(self) -> None:
        if self.pending_confirm is None:
            return
        action, target_id, _prompt = self.pending_confirm
        ok, reason = self._verify_pending_confirm(action, target_id)
        if not ok:
            self.pending_confirm = None
            self._pending_confirm_meta = None
            self.status_message = reason
            self.status_error = True

    def handle_key(self, key: str) -> None:
        if self.help_open:
            if key in ("?", "esc", "q", "enter"):
                self.help_open = False
            return

        if self.inspect_text:
            total_lines = len(self.inspect_text.splitlines()) + 1
            if key in ("esc", "q", "i", "enter"):
                self.inspect_text = ""
                self.inspect_offset = 0
                if self.inspect_pending:
                    self.inspect_pending = False
                    if self.task_runner is not None:
                        self.task_runner.cancel_slot("inspect")
            elif key in ("j", "down"):
                self.inspect_offset = min(max(0, total_lines - 1), self.inspect_offset + 1)
            elif key in ("k", "up"):
                self.inspect_offset = max(0, self.inspect_offset - 1)
            elif key in ("ctrl-d", "pgdn"):
                self.inspect_offset = min(max(0, total_lines - 1), self.inspect_offset + 10)
            elif key in ("ctrl-u", "pgup"):
                self.inspect_offset = max(0, self.inspect_offset - 10)
            elif key in ("g", "home"):
                self.inspect_offset = 0
            elif key in ("G", "end"):
                self.inspect_offset = max(0, total_lines - 1)
            return

        if self.pending_confirm is not None:
            action, target_id, _prompt = self.pending_confirm
            self.pending_confirm = None
            if key in ("y", "Y"):
                meta_snap = dict(self._pending_confirm_meta) if self._pending_confirm_meta is not None else None
                ok_verify, verify_err = self._verify_pending_confirm(action, target_id)
                self._pending_confirm_meta = None
                if not ok_verify:
                    self.status_message = verify_err
                    self.status_error = True
                    return
                snap_ref = self.snapshot
                if self.task_runner is not None:
                    if self.task_runner.mutation_in_flight():
                        self.status_message = "Action already in progress"
                        self.status_error = False
                    else:
                        verb = {
                            "stop": "Stopping",
                            "restart": "Restarting",
                            "reap": "Reaping",
                        }.get(action, f"{action.capitalize()}ing")
                        target = target_id or "orphans"
                        self.status_message = f"{verb} {target}..."
                        self.status_error = False
                        gen = self.task_runner.submit(
                            "mutation",
                            lambda act=action, tid=target_id, sr=snap_ref, ms=meta_snap: run_hermes_action(
                                act,
                                tid,
                                apply=(act == "reap"),
                                hermes_home=self.hermes_home,
                                runner=self.runner,
                                hermes_bin=self.hermes_bin,
                                snapshot=sr,
                                expected_identity=ms if act in ("stop", "restart") else None,
                            ),
                            kind="mutation",
                            dedupe=True,
                        )
                        if gen is None:
                            self.status_message = "Action already in progress"
                            self.status_error = False
                else:
                    ok, msg = run_hermes_action(
                        action,
                        target_id,
                        apply=(action == "reap"),
                        hermes_home=self.hermes_home,
                        runner=self.runner,
                        hermes_bin=self.hermes_bin,
                        snapshot=snap_ref,
                        expected_identity=meta_snap if action in ("stop", "restart") else None,
                    )
                    self.status_message = msg
                    self.status_error = not ok
                    self.refresh()
            else:
                self._pending_confirm_meta = None
                self.status_message = f"Cancelled {action}"
                self.status_error = False
            return

        if self.filter_active:
            if key == "enter":
                self.filter_active = False
            elif key == "esc":
                self.filter_text = ""
                self.filter_active = False
                self._clamp_selection()
            elif key == "backspace":
                self.filter_text = self.filter_text[:-1]
                self._clamp_selection()
            elif key == "ctrl-u":
                self.filter_text = ""
                self._clamp_selection()
            elif len(key) == 1 and key >= " ":
                self.filter_text += key
                self._clamp_selection()
            return

        vis = self.visible_processes()
        self.viewport.total = len(vis)
        self.viewport.selected = self.selected_idx

        if key in ("j", "down"):
            if vis:
                self.viewport.move(1)
                self.selected_idx = self.viewport.selected
                self.selected_key = _process_identity_key(vis[self.selected_idx])
            self.status_message = ""
        elif key in ("k", "up"):
            if vis:
                self.viewport.move(-1)
                self.selected_idx = self.viewport.selected
                self.selected_key = _process_identity_key(vis[self.selected_idx])
            self.status_message = ""
        elif key in ("g", "home"):
            if vis:
                self.selected_idx = 0
                self.viewport.selected = 0
                self.viewport.scroll_into_view()
                self.selected_key = _process_identity_key(vis[self.selected_idx])
            self.status_message = ""
        elif key in ("G", "end"):
            if vis:
                self.selected_idx = len(vis) - 1
                self.viewport.selected = self.selected_idx
                self.viewport.scroll_into_view()
                self.selected_key = _process_identity_key(vis[self.selected_idx])
            self.status_message = ""
        elif key in ("ctrl-d", "pgdn"):
            if vis:
                self.viewport.page(1)
                self.selected_idx = self.viewport.selected
                self.selected_key = _process_identity_key(vis[self.selected_idx])
            self.status_message = ""
        elif key in ("ctrl-u", "pgup"):
            if vis:
                self.viewport.page(-1)
                self.selected_idx = self.viewport.selected
                self.selected_key = _process_identity_key(vis[self.selected_idx])
            self.status_message = ""
        elif key == "/":
            self.filter_active = True
            self.status_message = ""
        elif key == "esc" and self.filter_text:
            self.filter_text = ""
            self._clamp_selection()
        elif key == "t":
            self.tree = not self.tree
            self._clamp_selection()
        elif key == "o":
            self.orphans_only = not self.orphans_only
            self._clamp_selection()
        elif key == "e":
            self.hide_exited = not self.hide_exited
            self._clamp_selection()
        elif key == "?":
            self.help_open = True
        elif key == "r":
            if self.task_runner is not None:
                self.request_refresh(manual=True)
            else:
                self.refresh()
                self.status_message = "Refreshed"
                self.status_error = False
        elif key in ("i", "enter"):
            proc = self.selected_process()
            if proc is None:
                self.status_message = "No process selected"
                self.status_error = True
            elif self.task_runner is not None:
                target_id = proc["id"]
                self.inspect_text = f"Inspecting {target_id}..."
                self.inspect_offset = 0
                self.inspect_pending = True
                self.status_message = ""
                self.status_error = False
                self.task_runner.submit(
                    "inspect",
                    lambda tid=target_id: run_hermes_action(
                        "inspect",
                        tid,
                        hermes_home=self.hermes_home,
                        runner=self.runner,
                        hermes_bin=self.hermes_bin,
                    ),
                    kind="read",
                    replace=True,
                )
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
                    self.inspect_offset = 0
                    self.status_message = ""
                    self.status_error = False
                else:
                    self.status_message = msg
                    self.status_error = True
        elif key == "s":
            proc = self.selected_process()
            ok_id, err_id = _validate_target_identity(proc, self.snapshot)
            if not ok_id or proc is None:
                self.status_message = err_id
                self.status_error = True
            else:
                clean_id = _as_str(proc.get("id")).strip()
                pid = _as_int(proc.get("pid"))
                self.pending_confirm = (
                    "stop",
                    clean_id,
                    f"Stop {clean_id} (pid={pid}) via `hermes stop`?",
                )
                self._pending_confirm_meta = {
                    "action": "stop",
                    "id": clean_id,
                    "pid": pid,
                    "create_time": _as_float(proc.get("create_time")),
                    "boot_id": _as_str(proc.get("boot_id")).strip(),
                    "boot_start": _as_float(proc.get("boot_start")),
                    "subsystem": _as_str(proc.get("subsystem")).strip().lower(),
                    "command": _as_str(proc.get("command")).strip(),
                    "snapshot_gen": self._snapshot_gen,
                }
        elif key == "R":
            proc = self.selected_process()
            ok_id, err_id = _validate_target_identity(proc, self.snapshot)
            if not ok_id or proc is None:
                self.status_message = err_id
                self.status_error = True
            else:
                clean_id = _as_str(proc.get("id")).strip()
                pid = _as_int(proc.get("pid"))
                self.pending_confirm = (
                    "restart",
                    clean_id,
                    f"Restart {clean_id} (pid={pid}) via `hermes restart`?",
                )
                self._pending_confirm_meta = {
                    "action": "restart",
                    "id": clean_id,
                    "pid": pid,
                    "create_time": _as_float(proc.get("create_time")),
                    "boot_id": _as_str(proc.get("boot_id")).strip(),
                    "boot_start": _as_float(proc.get("boot_start")),
                    "subsystem": _as_str(proc.get("subsystem")).strip().lower(),
                    "command": _as_str(proc.get("command")).strip(),
                    "snapshot_gen": self._snapshot_gen,
                }
        elif key == "x":
            if self.snapshot.get("fallback"):
                self.status_message = "Reap disabled in fallback mode (hermes ps unavailable)"
                self.status_error = True
            elif self.task_runner is not None:
                self.status_message = "Checking reap candidates..."
                self.status_error = False
                self._reap_preview_gen = self._snapshot_gen
                self.task_runner.submit(
                    "reap-preview",
                    lambda: run_hermes_action(
                        "reap",
                        apply=False,
                        hermes_home=self.hermes_home,
                        runner=self.runner,
                        hermes_bin=self.hermes_bin,
                    ),
                    kind="read",
                    dedupe=True,
                )
            else:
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
                        "Apply reap (`hermes reap --apply`)?",
                    )
                    self._pending_confirm_meta = {
                        "action": "reap",
                        "snapshot_gen": self._snapshot_gen,
                    }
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
            inspect_offset=self.inspect_offset,
            hide_exited=self.hide_exited,
            filter_text=self.filter_text,
            filter_active=self.filter_active,
            help_open=self.help_open,
            viewport=self.viewport,
        )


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
    - Pending lifecycle action (confirmation / manual refresh / mutation): 500ms
    - Visible: 2s
    - Hidden: 10s

    A routine background refresh does NOT pin the fast interval: it is already
    in flight, dedupe rejects a second submit, so shortening the interval only
    spins. Only reader actions are "pending" here.
    """
    if ctrl.has_pending_lifecycle():
        return pending_s
    if not visible:
        return hidden_s
    return visible_s


#: How long a refresh may stay outstanding before the loop stops trusting it.
#: ``hermes ps --json`` has a 10 s subprocess timeout, and the local path is
#: milliseconds, so anything older than this is a lost task, not slow work.
REFRESH_WATCHDOG_S = 15.0


class RefreshCadence:
    """Decides when the TUI asks for a new snapshot — and un-wedges a lost one.

    Local reasoning: one object, two timestamps, no globals.

    * ``last_accepted_at`` — when a submit was last ACCEPTED. Only advancing
      this on a real submit is what kept the old loop from believing it had
      refreshed when dedupe had silently rejected the request.
    * ``in_flight_since`` — when the current refresh started. If it outlives
      ``watchdog_s`` the task is treated as lost: the caller force-submits
      (``replace=True`` bypasses dedupe) and re-arms, so a wedged slot can cost
      one stale interval instead of freezing the pane forever.
    """

    def __init__(self, watchdog_s: float = REFRESH_WATCHDOG_S) -> None:
        self.watchdog_s = float(watchdog_s)
        self.last_accepted_at: Optional[float] = None
        self.in_flight_since: Optional[float] = None

    def stalled(self, now: float) -> bool:
        return (self.in_flight_since is not None
                and (now - self.in_flight_since) >= self.watchdog_s)

    def due(self, now: float, poll_s: float) -> bool:
        if self.last_accepted_at is None:
            return True
        return (now - self.last_accepted_at) >= poll_s

    def note_submitted(self, now: float, *, restart: bool = False) -> None:
        self.last_accepted_at = now
        if restart or self.in_flight_since is None:
            self.in_flight_since = now

    def note_result(self, now: float) -> None:
        self.in_flight_since = None
        self.last_accepted_at = now


def refresh_decision(ctrl: "ProcessesController", cadence: "RefreshCadence",
                     now: float, poll_s: float, *,
                     blocked: bool = False) -> Tuple[bool, bool]:
    """``(should_request, force)`` for one turn of the TUI loop.

    ``blocked`` is the existing rule that a confirmation prompt, an inspect
    overlay, or the help screen owns the screen and must not be repainted by a
    poll. ``force`` is the watchdog escape: a refresh that has been in flight
    longer than ``cadence.watchdog_s`` is treated as lost and re-submitted with
    dedupe bypassed, so the pane can never freeze on stale data.
    """
    if blocked:
        return False, False
    if not cadence.due(now, poll_s):
        return False, False
    return True, (ctrl.refresh_in_flight() and cadence.stalled(now))


def _query_tmux_pane_meta(tmuxio_mod: Any, pane_id: str) -> Tuple[bool, bool]:
    """Return ``(pane_alive, visible)`` via a single tmux display-message call."""
    try:
        rc, out = tmuxio_mod.run(
            "display-message",
            "-p",
            "-t",
            pane_id,
            "#{window_active} #{session_attached}",
        )
    except Exception:
        return True, True
    if rc != 0:
        return False, False
    parts = (out or "").strip().split()
    if len(parts) < 2:
        return True, True
    try:
        win_active = parts[0] == "1"
        sess_attached = int(parts[1]) >= 1
        return True, (win_active and sess_attached)
    except (ValueError, TypeError):
        return True, True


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

    pane_id = os.environ.get("TMUX_PANE", "")
    term = tui.TerminalSession(mouse=True, hide_cursor=True, alt_screen=False)
    task_runner = tui.BackgroundTaskRunner(max_workers=3, on_complete=term.notify)
    ctrl = ProcessesController(
        hermes_home,
        tree=tree,
        orphans_only=orphans_only,
        runner=runner,
        hermes_bin=hermes_bin,
        task_runner=task_runner,
    )

    poller = tui.AdaptivePoller(
        pending_s=PENDING_POLL_S,
        visible_active_s=poll_s,
        visible_idle_s=5.0,
        idle_after_s=15.0,
        hidden_s=HIDDEN_POLL_S,
    )
    differ = tui.FrameDiffer()
    parser = ProcessInputParser()
    use_colour = tui.color_enabled(stream=sys.stdout)

    def _stop(*_args: Any) -> None:
        raise KeyboardInterrupt

    for _sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(_sig, _stop)
        except (OSError, ValueError):
            pass

    last_refresh = time.monotonic()
    last_pane_check = 0.0
    visible = True
    cadence = RefreshCadence()

    def _drain_all() -> bool:
        nonlocal visible
        refreshed = False
        for res in task_runner.drain():
            if res.slot == "pane-meta":
                if res.ok and isinstance(res.value, tuple) and len(res.value) == 2:
                    pane_alive, visible = res.value
                    if not pane_alive:
                        return False
            else:
                if res.slot == "refresh":
                    refreshed = True
                ctrl.apply_task_result(res)
        if refreshed:
            cadence.note_result(time.monotonic())
        return True

    try:
        with term:
            if ctrl.request_refresh(manual=False):
                cadence.note_submitted(time.monotonic())
            while not ctrl.quit_requested:
                if not _drain_all():
                    return 0

                width, height = term.terminal_size(default=(100, 30))
                frame = ctrl.render(width=width, height=height, colour=use_colour)
                differ.render(frame, width, height, clear_screen=False)

                now = time.monotonic()
                if pane_id and (now - last_pane_check >= 2.0):
                    if (
                        task_runner.submit(
                            "pane-meta",
                            lambda pid=pane_id: _query_tmux_pane_meta(tmuxio, pid),
                            kind="read",
                            dedupe=True,
                        )
                        is not None
                    ):
                        last_pane_check = now

                if ctrl.has_pending_lifecycle():
                    poller.mark_pending()
                else:
                    poller.clear_pending()

                cur_poll_s = poller.interval(visible=visible)
                wait_s = max(0.05, cur_poll_s - (now - last_refresh))
                if parser._parser._buf == "\x1b":
                    wait_s = min(wait_s, 0.018)
                raw_in, resized, eof, woken = term.wait_event(wait_s)

                if resized:
                    differ.invalidate()

                if raw_in:
                    poller.mark_activity()
                    for key in parser.feed(raw_in):
                        ctrl.handle_key(key)
                        if key == "r":
                            last_refresh = time.monotonic()
                        if ctrl.quit_requested:
                            break
                elif not woken and not resized:
                    for key in parser.flush():
                        ctrl.handle_key(key)
                        if ctrl.quit_requested:
                            break

                if woken:
                    if not _drain_all():
                        return 0

                if eof and not raw_in:
                    # Stdin closed; continue polling or exit if non-interactive
                    pass

                if cadence.due(time.monotonic(), cur_poll_s):
                    blocked = (ctrl.pending_confirm is not None or bool(ctrl.inspect_text)
                               or ctrl.help_open)
                    should, force = refresh_decision(ctrl, cadence, time.monotonic(),
                                                     cur_poll_s, blocked=blocked)
                    if should:
                        now_m = time.monotonic()
                        if ctrl.request_refresh(manual=False, force=force):
                            cadence.note_submitted(now_m, restart=force)
                        else:
                            # Deduped: a refresh is genuinely in flight and its
                            # result arrives on the completion wakeup. Do not
                            # advance the in-flight clock, and do not spin: the
                            # watchdog turns a lost task into a forced resubmit.
                            cadence.last_accepted_at = now_m
                    last_refresh = time.monotonic()
            task_runner.shutdown(timeout_s=0.05)
    except KeyboardInterrupt:
        return 0
    finally:
        task_runner.shutdown(timeout_s=0.05)
    return 0
