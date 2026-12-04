"""Pure, deterministic renderer for the agents overview.

No imports from ``hermes_tmux.state``: this module accepts any object exposing
the documented attributes (plain ``getattr`` with defaults), so it is testable
in isolation with a local stub.

The overview answers three questions in this order and gives each a section:
what is running now, what needs a look, and what finished recently. A worker is
named by the task it was given; model, elapsed time and location are secondary
and sit on a dimmer line. History is one restrained line per worker and never
pushes live work off the pane.

Every line is at most ``width`` columns and has no trailing whitespace. Colour
is optional (``colour=True`` adds SGR sequences); the uncoloured text is the
same characters, so ``status`` in a pipe and the pane agree.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import labels
from .tui import sanitize as _tui_sanitize
from .tui.tokens import PALETTE

STALL_AFTER_S = 600  # 10 minutes; display-only, never a failure claim
#: A failure nobody looked at stops asking for attention after this long. An
#: alert that can never clear is not an alert: before this rule two failures
#: from the previous day kept the badge lit permanently.
ATTENTION_TTL_S = 2 * 3600
#: Recent-history rows shown by default. Enough to see the last wave of work.
RECENT_ROWS = 6
#: Text is easier to scan in a column than across a 188-column pane.
MAX_CONTENT_WIDTH = 118
WIDE_CONTENT_WIDTH = 136
_SKEW_TOLERANCE_S = 5.0

_FAIL_STATES = ("failed", "fail", "error", "errored", "crashed", "interrupted",
                "cancelled", "canceled", "timeout", "timed_out", "killed",
                "stalled", "unknown")

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return ""
    try:
        return str(value)
    except Exception:
        return ""


def _clean(value: Any) -> str:
    """Collapse every run of whitespace/control characters to a single space."""
    text = _tui_sanitize.defuse(_as_text(value))
    return " ".join(text.split())


def _clip_cell(text: str, width: int) -> str:
    if width <= 0:
        return ""
    return labels.take_cells(text, width)


def _fit_line(text: str, width: int) -> str:
    """Hard guarantee: no trailing whitespace, never wider than ``width`` cells."""
    if width <= 0:
        return ""
    text = _CTRL_RE.sub(" ", text)
    return labels.take_cells(text, width).rstrip()


def _parse_dt(value: Any) -> Optional[datetime]:
    """Accept epoch timestamps, 'YYYY-MM-DD HH:MM:SS', and ISO-8601 (local naive)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value))
        except (ValueError, OverflowError, OSError):
            return None
    text = _as_text(value).strip()
    if not text:
        return None
    if re.match(r"^-?\d+(?:\.\d+)?$", text):
        try:
            return datetime.fromtimestamp(float(text))
        except (ValueError, OverflowError, OSError):
            return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = text.replace("T", " ", 1) if "T" in text and " " not in text else text
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _humanise(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "?"
    if total < 0:
        total = 0
    if total < 60:
        return "%ds" % total
    if total < 3600:
        return "%dm" % (total // 60)
    hours = total // 3600
    minutes = (total % 3600) // 60
    return "%dh%02dm" % (hours, minutes)


def _activity_at(worker: Any) -> Optional[datetime]:
    """Best available timestamp of the worker's most recent known activity."""
    explicit: List[datetime] = []
    for attr in ("completed_at", "last_event", "last_log_at", "last_activity", "last_seen", "updated_at"):
        dt = _parse_dt(getattr(worker, attr, None))
        if dt is not None:
            explicit.append(dt)
    if explicit:
        return max(explicit)
    started = _parse_dt(getattr(worker, "started", None))
    if started is not None:
        duration = getattr(worker, "duration_s", None)
        if isinstance(duration, (int, float)):
            try:
                return started + timedelta(seconds=float(duration))
            except (OverflowError, ValueError):
                return started
        return started
    return None


_LIVE_STATES = ("running", "run", "active", "started", "finalizing",
                "waiting_to_resume", "pending", "queued", "dispatched",
                "in_progress", "starting")


def _state_label(worker: Any, now: datetime) -> str:
    raw = _clean(getattr(worker, "state", "")).lower()
    if raw == "stalling":
        return "stall"
    if raw in _LIVE_STATES:
        activity = _activity_at(worker)
        if activity is not None:
            # A transcript only carries a time of day, joined to the manifest's
            # date. Across midnight that lands in the future, which would make a
            # healthy worker look stalled by hours; clamp instead of guessing.
            if activity > now:
                activity = now
            if (now - activity).total_seconds() > STALL_AFTER_S:
                return "stall"
        return "run"
    if raw in ("done", "completed", "complete", "success", "succeeded", "finished"):
        return "done"
    if raw in _FAIL_STATES:
        return "fail"
    if raw in ("stall", "stale"):
        return "stall"
    if not raw:
        return "other"[:5]
    return ((_clean(getattr(worker, "state", "")) or "other")[:5]) or "-"


def _is_reviewer(worker: Any) -> bool:
    return _clean(getattr(worker, "role", "")).lower().startswith("rev")


def _review_status(worker: Any) -> str:
    review = getattr(worker, "review", None)
    if not isinstance(review, dict):
        return "unreviewed"
    status = _clean(review.get("status", "")).lower()
    if status in ("recorded", "failed", "unreviewed"):
        return status
    return "unreviewed"


def _review_note(worker: Any) -> str:
    """'review: recorded (who)' when the registry holds an entry, else ''."""
    if _review_status(worker) != "recorded":
        return ""
    review = getattr(worker, "review", None)
    reviewer = _clean(review.get("reviewer_model")) if isinstance(review, dict) else ""
    # Name the reviewer when one was recorded: an unattributed badge cannot be
    # told apart from a self-assessment. A manual record has no model.
    return "review: recorded (%s)" % (reviewer.rsplit("/", 1)[-1] if reviewer else "manual")


def _key_label(worker: Any) -> str:
    """Short handle for commands: last 8 of the delegation id, '#', task index."""
    delegation_id = _clean(getattr(worker, "delegation_id", "")) or "-"
    index = getattr(worker, "task_index", "")
    return "%s#%s" % (delegation_id[-8:], _as_text("" if index is None else index).strip() or "-")


def _elapsed(worker: Any, now: datetime) -> Optional[float]:
    started = _parse_dt(getattr(worker, "started", None))
    if started is None:
        return None
    return max(0.0, (now - started).total_seconds())


def _ran_for(worker: Any) -> Optional[float]:
    duration = getattr(worker, "duration_s", None)
    if isinstance(duration, (int, float)):
        return float(duration)
    started = _parse_dt(getattr(worker, "started", None))
    ended = _parse_dt(getattr(worker, "last_event", None))
    if started is not None and ended is not None and ended >= started:
        return (ended - started).total_seconds()
    return None


def _ago(worker: Any, now: datetime) -> str:
    activity = _activity_at(worker)
    if activity is None:
        return ""
    delta = (now - activity).total_seconds()
    if delta < -_SKEW_TOLERANCE_S:
        return "?"
    return _humanise(max(0.0, delta)) + " ago"


def _error_pending(worker: Any) -> bool:
    pending = getattr(worker, "error_pending", None)
    if isinstance(pending, bool):
        return pending
    return bool(_clean(getattr(worker, "last_error", None)))


def classify(workers: Iterable[Any], now: Optional[datetime] = None,
             seen: Iterable[str] = (), since: Any = None) -> Dict[str, List[Any]]:
    """Split workers into running / attention / recent.

    ``attention`` is a failure nobody has opened yet and that is still fresh.
    ``seen`` names workers whose tab the reader has looked at; it comes from the
    workspace layout and is empty when there is none (``status`` outside tmux).
    ``since`` is when the workspace came up (epoch seconds): a run that ended
    before then is history, the same rule that decides it gets no tab.
    Stalled workers stay under ``running``: they have not finished, and the
    silence is shown on their row.
    """
    now = now or datetime.now()
    seen = set(seen)
    try:
        floor = datetime.fromtimestamp(float(since)) if since else None
    except (TypeError, ValueError, OverflowError, OSError):
        floor = None
    groups: Dict[str, List[Any]] = {"running": [], "attention": [], "recent": []}
    for worker in workers:
        if worker is None:
            continue
        kind = labels.state_kind(_state_label(worker, now))
        if kind in ("run", "stall"):
            groups["running"].append(worker)
            continue
        if kind == "fail" and str(getattr(worker, "key", "")) not in seen:
            activity = _activity_at(worker)
            if activity is not None and (activity - now).total_seconds() > _SKEW_TOLERANCE_S:
                fresh = False
            else:
                fresh = activity is None or (now - activity).total_seconds() <= ATTENTION_TTL_S
            if fresh and not (floor is not None and activity is not None and activity < floor):
                groups["attention"].append(worker)
                continue
        groups["recent"].append(worker)

    def _started(worker: Any) -> datetime:
        return _parse_dt(getattr(worker, "started", None)) or datetime.min

    def _latest(worker: Any) -> datetime:
        activity = _activity_at(worker)
        if activity is None or (activity - now).total_seconds() > _SKEW_TOLERANCE_S:
            return datetime.min
        return activity

    groups["running"].sort(key=_started)                 # oldest first: stable rows
    groups["attention"].sort(key=_latest, reverse=True)
    groups["recent"].sort(key=_latest, reverse=True)
    return groups


def summary(groups: Dict[str, List[Any]], now: Optional[datetime] = None) -> Dict[str, int]:
    """Counts behind the header and the tab badge (one definition for both)."""
    now = now or datetime.now()
    stalled = sum(1 for w in groups["running"] if _state_label(w, now) == "stall")
    return {"running": len(groups["running"]) - stalled, "stalled": stalled,
            "attention": len(groups["attention"])}


# --------------------------------------------------------------------------- #
# drawing
# --------------------------------------------------------------------------- #

BOLD, DIM = "1", "2"
# Colour policy: primary text is the terminal's own foreground (bold for
# emphasis), so it is legible on any theme, light or dark. Secondary text is a
# mid grey from the 256-colour cube that holds up on both. Accents are fixed
# 256-colour indexes, the same ones the status line uses. Nothing here needs
# truecolor.


class _Pen:
    """Builds lines from styled segments while tracking the visible width."""

    def __init__(self, width: int, colour: bool) -> None:
        self.width = max(1, width)
        self.colour = colour
        self.lines: List[str] = []

    def style(self, text: str, *codes: str) -> str:
        if not self.colour or not text or not codes:
            return text
        return "\033[%sm%s\033[0m" % (";".join(codes), text)

    def line(self, *segments: Tuple[str, Tuple[str, ...]]) -> None:
        """Append one line; segments are (text, codes). Clipped to ``width`` cells."""
        room = self.width
        out: List[Tuple[str, Tuple[str, ...]]] = []
        plain = ""
        for text, codes in segments:
            text = _CTRL_RE.sub(" ", text)
            if room <= 0:
                break
            text = labels.take_cells(text, room)
            room -= labels.cell_width(text)
            plain += text
            out.append((text, codes))
        # Trailing whitespace is dropped from the last segments so a pane never
        # repaints blank cells and a pipe never carries padding.
        keep = len(plain.rstrip())
        rendered, used = "", 0
        for text, codes in out:
            if used >= keep:
                break
            text = text[:keep - used]
            used += len(text)
            rendered += self.style(text, *codes)
        self.lines.append(rendered)

    def blank(self) -> None:
        self.lines.append("")

    def split(self, left: Sequence[Tuple[str, Tuple[str, ...]]],
              right: Sequence[Tuple[str, Tuple[str, ...]]]) -> None:
        """Left segments, then right segments flush against the content edge."""
        right_len = sum(labels.cell_width(t) for t, _ in right)
        left_room = max(0, self.width - right_len - (2 if right_len else 0))
        fitted: List[Tuple[str, Tuple[str, ...]]] = []
        used = 0
        for text, codes in left:
            text = labels.take_cells(text, max(0, left_room - used))
            used += labels.cell_width(text)
            fitted.append((text, codes))
        pad = self.width - used - right_len
        self.line(*fitted, (" " * max(0, pad), ()), *right)


def _fg(index: int) -> str:
    return "38;5;%d" % index


def _fit(text: str, width: int, ascii_mode: bool) -> str:
    return labels.clip(text, width, "..." if ascii_mode else "\u2026")


def _tab_segment(worker: Any, tabs: Optional[Dict[str, Any]],
                 spaced: bool = False) -> List[Tuple[str, Tuple[str, ...]]]:
    index = (tabs or {}).get(str(getattr(worker, "key", "")))
    if index in (None, ""):
        return []
    return [(("  " if spaced else "") + "tab %s" % index, (_fg(PALETTE.blue),))]


def _meta(parts: Iterable[str], ascii_mode: bool) -> str:
    sep = " | " if ascii_mode else " \u00b7 "
    return sep.join(part for part in parts if part)


_MD = re.compile(r"\*{1,3}|`|^#+\s*|^\s*[-\u2022]\s+")


def _excerpt(text: Any) -> str:
    """A worker's own words as one plain line (markdown markers removed).

    A report usually opens with its conclusion and continues with headings and
    tables; the excerpt stops where those begin.
    """
    raw = _as_text(text)
    for mark in ("\n#", " ## ", " | ", "```"):
        at = raw.find(mark)
        if at > 12:
            raw = raw[:at]
    return _clean(_MD.sub("", raw)).rstrip(" :-")


def _title_line(pen: _Pen, worker: Any, kind: str, tabs: Optional[Dict[str, Any]],
                ascii_mode: bool, right: Sequence[Tuple[str, Tuple[str, ...]]] = (),
                title_codes: Tuple[str, ...] = (BOLD,),
                glyph_colour: Optional[int] = None,
                selected: bool = False,
                prefix: str = "") -> None:
    """Glyph, task title, and whatever is pinned to the right edge."""
    right = list(right) + _tab_segment(worker, tabs, bool(right))
    prefix_w = labels.cell_width(prefix)
    room = pen.width - 4 - prefix_w - sum(labels.cell_width(t) for t, _ in right) - (2 if right else 0)
    colour = labels.colour(kind) if glyph_colour is None else glyph_colour
    if selected:
        lead = ("> " if ascii_mode else "\u25b8 ", (BOLD, _fg(PALETTE.blue)))
        t_codes = tuple(dict.fromkeys(title_codes + (BOLD,)))
    else:
        lead = ("  ", ())
        t_codes = title_codes
    left_segs: List[Tuple[str, Tuple[str, ...]]] = [lead]
    if prefix:
        left_segs.append((prefix, (_fg(243),)))
    left_segs.append((labels.glyph(kind, ascii_mode) + " ", (_fg(colour),)))
    left_segs.append((_fit(labels.title(getattr(worker, "goal", "")), room, ascii_mode), t_codes))
    pen.split(left_segs, right)


def _running_rows(pen: _Pen, worker: Any, now: datetime,
                  tabs: Optional[Dict[str, Any]], ascii_mode: bool,
                  selected: bool = False,
                  prefix: str = "",
                  detail_lead: str = "    ") -> None:
    kind = labels.state_kind(_state_label(worker, now))
    _title_line(pen, worker, kind, tabs, ascii_mode, selected=selected, prefix=prefix)
    sep = " | " if ascii_mode else " \u00b7 "
    wide, narrow = pen.width >= 90, pen.width < 60
    tools = getattr(worker, "tool_count", 0) or 0
    activity = _activity_at(worker)
    quiet_s = (now - activity).total_seconds() if activity is not None else None
    phase = _clean(getattr(worker, "phase", None)).lower()
    call = _clean(getattr(worker, "last_call", None)) or _clean(getattr(worker, "last_tool", None))
    last_tool = _clean(getattr(worker, "last_tool", None))
    show_key = pen.width >= 72 or (selected and pen.width >= 54)
    key = _key_label(worker) if show_key else ""
    note = _review_note(worker)
    note_seg = (sep + note) if (note and wide) else ""

    def _room(parts: List[str]) -> int:
        lead = detail_lead + _meta(parts, ascii_mode)
        return max(
            0,
            pen.width
            - labels.cell_width(lead)
            - labels.cell_width(sep)
            - (labels.cell_width(key) + 2 if key else 0)
            - labels.cell_width(note_seg),
        )

    # Secondary facts leave in order of how little they are missed: the id,
    # the tool count, then the model. Elapsed time and the current activity stay.
    model_text = "" if narrow else labels.model_short(getattr(worker, "model", None))
    parts = [model_text] if model_text else []
    parts.append(labels.duration(_elapsed(worker, now)))
    if kind != "stall" and quiet_s is not None and quiet_s >= 15:
        parts.append("last %s" % _humanise(quiet_s))
    if wide and tools:
        parts.append("%d tool%s" % (tools, "" if tools == 1 else "s"))
    left: List[Tuple[str, Tuple[str, ...]]] = [(detail_lead + _meta(parts, ascii_mode), (_fg(PALETTE.dim),))]
    room = _room(parts)
    # A failure stays legible at every width the row is shown, so the model
    # yields before the marker's own words are shortened.
    if _error_pending(worker) and model_text:
        needed = labels.cell_width("last call failed: " + (call or "?"))
        if room < needed:
            parts = parts[1:]
            left = [(detail_lead + _meta(parts, ascii_mode), (_fg(PALETTE.dim),))]
            room = _room(parts)
    if kind == "stall":
        quiet = _humanise(quiet_s) if (quiet_s is not None and quiet_s >= 0) else "?"
        left.append((sep + "no output for %s" % quiet, (_fg(PALETTE.amber),)))
    elif _error_pending(worker):
        err_prefix = "last call failed: "
        if room > len(err_prefix) + 2:
            err_text = err_prefix + _fit(call or "?", room - len(err_prefix), ascii_mode)
        else:
            err_text = _fit(err_prefix + (call or "?"), room, ascii_mode)
        left.append((sep + err_text, (_fg(PALETTE.red),)))
    elif phase == "tool":
        if call:
            left.append((sep + _fit(call, room, ascii_mode), ()))
    elif phase == "result":
        msg = ("waiting" + sep + "last: %s" % last_tool) if last_tool else "waiting"
        left.append((sep + _fit(msg, room, ascii_mode), (_fg(246),)))
    elif phase == "think":
        msg = ("thinking after %s" % last_tool) if last_tool else "thinking"
        left.append((sep + _fit(msg, room, ascii_mode), (_fg(246),)))
    elif phase == "assistant":
        msg = ("responding after %s" % last_tool) if last_tool else "responding"
        left.append((sep + _fit(msg, room, ascii_mode), (_fg(246),)))
    elif phase in ("user", "start", "none", ""):
        left.append((sep + _fit("starting", room, ascii_mode), (_fg(246),)))
    elif call:
        left.append((sep + _fit(call, room, ascii_mode), ()))
    if note_seg:
        left.append((note_seg, (_fg(PALETTE.dim),)))
    pen.split(left, [(key, (_fg(243),))] if key else [])


def _attention_rows(pen: _Pen, worker: Any, now: datetime,
                    tabs: Optional[Dict[str, Any]], ascii_mode: bool,
                    selected: bool = False) -> None:
    _title_line(pen, worker, "fail", tabs, ascii_mode, selected=selected)
    reason = _clean(getattr(worker, "exit_reason", None)) or _clean(getattr(worker, "state", ""))
    # "run ended", not "task failed": this line states how the agent run
    # stopped, which Hermes recorded. Whether the work itself is good is not
    # something this tool knows; the worker's last report is quoted below so
    # the reader can weigh the two.
    parts = ["run ended: %s after %s" % (reason or "error", labels.duration(_ran_for(worker))),
             _ago(worker, now)]
    if pen.width >= 90:
        parts += [labels.model_short(getattr(worker, "model", None)), _key_label(worker),
                  _review_note(worker)]
    elif pen.width >= 72:
        parts += [labels.model_short(getattr(worker, "model", None)), _key_label(worker)]
    elif selected and pen.width >= 54:
        parts.append(_key_label(worker))
    pen.line(("    " + _fit(_meta(parts, ascii_mode), pen.width - 4, ascii_mode), (_fg(PALETTE.amber),)))
    error = labels.error_text(getattr(worker, "last_error", None))
    if error:
        pen.line(("    " + _fit(error, pen.width - 4, ascii_mode), (_fg(PALETTE.red),)))
    said = _excerpt(getattr(worker, "last_message", None))
    if said:
        lead = "    last report: "
        pen.line((lead, (_fg(PALETTE.dim),)),
                 (_fit(said, pen.width - len(lead), ascii_mode), ()))


def _recent_rows(pen: _Pen, worker: Any, now: datetime, tabs: Optional[Dict[str, Any]],
                 ascii_mode: bool, detail: bool, selected: bool = False,
                 prefix: str = "", detail_lead: str = "    ") -> None:
    kind = labels.state_kind(_state_label(worker, now))
    reason = _clean(getattr(worker, "exit_reason", None)).lower()
    cut_short = kind == "done" and reason not in ("", "completed", "done", "success")
    _title_line(pen, worker, kind, tabs, ascii_mode,
                right=[(_ago(worker, now), (_fg(PALETTE.dim),))], title_codes=(),
                glyph_colour=PALETTE.amber if cut_short else None, selected=selected, prefix=prefix)
    if not detail:
        return
    sep = " | " if ascii_mode else " \u00b7 "
    parts = [labels.duration(_ran_for(worker))]
    if pen.width >= 72:
        parts.append(labels.model_short(getattr(worker, "model", None)))
    left: List[Tuple[str, Tuple[str, ...]]] = [(detail_lead + _meta(parts, ascii_mode), (_fg(PALETTE.dim),))]
    if (cut_short or kind == "fail") and reason:
        left.append((sep + reason, (_fg(PALETTE.amber),)))
    note = _review_note(worker)
    if note:
        left.append((sep + note, (_fg(PALETTE.dim),)))
    # What came out of it, in the worker's words: the line that makes a row a
    # task instead of a table entry.
    said = _excerpt(getattr(worker, "summary", None) or getattr(worker, "last_message", None))
    show_key = pen.width >= 72 or (selected and pen.width >= 54)
    key = _key_label(worker) if show_key else ""
    room = pen.width - sum(labels.cell_width(t) for t, _ in left) - labels.cell_width(sep) - (labels.cell_width(key) + 2 if key else 0)
    if said and room >= 16:
        left.append((sep, (_fg(243),)))
        left.append((_fit(said, room, ascii_mode), (_fg(246),)))
    pen.split(left, [(key, (_fg(243),))] if key else [])


def _header(pen: _Pen, counts: Dict[str, int], session_label: str, ascii_mode: bool) -> None:
    sep = " | " if ascii_mode else " \u00b7 "
    left: List[Tuple[str, Tuple[str, ...]]] = [("  HERMES AGENTS", (BOLD,))]
    label = _clean(session_label)
    if label and pen.width >= 70:
        left.append((sep + label, (_fg(PALETTE.dim),)))
    right: List[Tuple[str, Tuple[str, ...]]] = []
    if counts["running"]:
        right.append(("%d running" % counts["running"], (BOLD, _fg(PALETTE.green))))
    if counts.get("stalled"):
        if right:
            right.append((sep, (_fg(PALETTE.dim),)))
        right.append(("%d stalled" % counts["stalled"], (BOLD, _fg(PALETTE.amber))))
    if counts["attention"]:
        if right:
            right.append((sep, (_fg(PALETTE.dim),)))
        words = "need%s attention" % ("s" if counts["attention"] == 1 else "") \
            if pen.width >= 70 else "attention"
        right.append(("%d %s" % (counts["attention"], words), (BOLD, _fg(PALETTE.red))))
    if not right:
        right.append(("idle", (_fg(PALETTE.dim),)))
    pen.split(left, right)


def _centre(lines: List[str], width: int, content: int) -> List[str]:
    """Sit the block in the middle of a pane wider than the content column."""
    margin = max(0, (width - content) // 2)
    if not margin:
        return lines
    pad = " " * margin
    return [(pad + line) if line else line for line in lines]


def _section(pen: _Pen, name: str) -> None:
    pen.blank()
    pen.line(("  " + name, (_fg(PALETTE.dim),)))


def _controls_footer(
    pen: _Pen,
    *,
    has_workers: bool,
    status_message: str = "",
    status_error: bool = False,
) -> Dict[str, Tuple[int, int, int]]:
    """Draw the quiet interactive transcript controls bar and return 0-margin hitboxes.

    Returns ``action -> (row_1based, col_start_1based, col_end_1based)`` before
    horizontal centring.
    """
    if pen.width >= 68:
        items = [
            ("tab", "[Enter] Tab"),
            ("open", "[o] Open (.md)"),
            ("finder", "[f] Finder"),
            ("copy", "[c] Copy"),
        ]
    elif pen.width >= 52:
        items = [
            ("tab", "[Enter] Tab"),
            ("open", "[o] .md"),
            ("finder", "[f] Finder"),
            ("copy", "[c] Copy"),
        ]
    else:
        items = [
            ("tab", "[Enter] Tab"),
            ("open", "[o] .md"),
            ("finder", "[f] Find"),
            ("copy", "[c] Copy"),
        ]
    row = len(pen.lines) + 1
    segs: List[Tuple[str, Tuple[str, ...]]] = [("  ", ())]
    col = 3  # 1-based column after leading 2 spaces
    boxes: Dict[str, Tuple[int, int, int]] = {}
    btn_codes: Tuple[str, ...] = (_fg(PALETTE.blue),) if has_workers else (_fg(243),)
    for idx, (action, label) in enumerate(items):
        if idx:
            segs.append(("  ", ()))
            col += 2
        w = labels.cell_width(label)
        if col <= pen.width:
            end = min(pen.width, col + w - 1)
            boxes[action] = (row, col, end)
        segs.append((label, btn_codes))
        col += w
    if has_workers and pen.width >= 48:
        hint = "j/k select" if pen.width >= 58 else "j/k"
        pen.split(segs, [(hint, (_fg(243),))])
    else:
        pen.line(*segs)
    msg = _clean(status_message)
    if msg:
        msg_codes = (_fg(PALETTE.red),) if status_error else (_fg(246),)
        pen.line(("  " + _fit(msg, max(1, pen.width - 2), ascii_mode=True), msg_codes))
    return boxes


def _group_by_delegation(workers: Sequence[Any]) -> List[Tuple[str, List[Any]]]:
    """Group workers by ``delegation_id`` in first-appearance order.

    Multi-task delegations are sorted by ``task_index`` ascending. Workers
    without a ``delegation_id`` stay ungrouped singletons.
    """
    order: List[str] = []
    buckets: Dict[str, List[Any]] = {}
    for idx, w in enumerate(workers):
        did = _clean(getattr(w, "delegation_id", ""))
        key = did if did else ("__solo_%d" % idx)
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(w)
    out: List[Tuple[str, List[Any]]] = []
    for key in order:
        items = buckets[key]
        if len(items) > 1:
            def _tidx(item: Any) -> int:
                try:
                    return int(getattr(item, "task_index", 0) or 0)
                except (TypeError, ValueError):
                    return 0
            items = sorted(items, key=_tidx)
        out.append((key, items))
    return out


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #


def render(
    workers: Iterable[Any],
    *,
    width: int = 110,
    height: Optional[int] = None,
    now: Optional[datetime] = None,
    session_label: str = "",
    live_root: Optional[str] = None,
    note: str = "",
    colour: bool = False,
    tabs: Optional[Dict[str, Any]] = None,
    seen: Iterable[str] = (),
    since: Any = None,
    ascii_mode: bool = False,
    recent_rows: int = RECENT_ROWS,
    selected_key: Optional[str] = None,
    controls: bool = False,
    status_message: str = "",
    status_error: bool = False,
    hit_map: Optional[Dict[str, Any]] = None,
) -> str:
    """Render the agents overview.

    ``tabs`` maps a worker key to the tmux window index showing its transcript.
    ``note`` carries an explicit failure line (a reader exception); it is
    printed instead of letting an empty list imply "no workers". ``height``
    bounds the block: history only ever takes rows the live sections left
    free. A pane too short for the live sections alone shows their first rows.
    Widths are counted in characters; double-width text (CJK) in a goal can
    overrun a line by a few columns.
    """
    width = int(width) if isinstance(width, int) else 110
    width = max(1, width)
    if now is None:
        now = datetime.now()
    worker_list: List[Any] = [w for w in workers if w is not None]
    if hit_map is not None:
        hit_map.clear()
        hit_map["worker_order"] = []
        hit_map["row_to_worker"] = {}
        hit_map["controls"] = {}
    if not worker_list or _clean(note):
        return render_empty(
            width=width, height=height, live_root=live_root, note=note,
            colour=colour, session_label=session_label,
            ascii_mode=ascii_mode, controls=controls,
            status_message=status_message, status_error=status_error,
            hit_map=hit_map,
        )

    content_width = WIDE_CONTENT_WIDTH if width >= 150 else MAX_CONTENT_WIDTH
    pen = _Pen(min(width, content_width), colour)
    groups = classify(worker_list, now, seen, since)
    _header(pen, summary(groups, now), session_label, ascii_mode)

    worker_order: List[str] = []
    row_to_worker: Dict[int, str] = {}
    # Each entry: (start_0idx_incl_lead, end_0idx_excl, wkey, section_header_0idx_or_None, batch_header_0idx_or_None)
    blocks: List[Tuple[int, int, str, Optional[int], Optional[int]]] = []
    sep = " | " if ascii_mode else " \u00b7 "

    def _record_worker(
        worker: Any,
        draw_fn,
        *,
        lead_idx: Optional[int] = None,
        sec_idx: Optional[int] = None,
        batch_idx: Optional[int] = None,
    ) -> None:
        wkey = str(getattr(worker, "key", "") or "")
        block_start = lead_idx if lead_idx is not None else len(pen.lines)
        start_row = len(pen.lines) + 1
        draw_fn()
        end_row = len(pen.lines)
        if wkey:
            worker_order.append(wkey)
            for r in range(start_row, end_row + 1):
                row_to_worker[r] = wkey
        blocks.append((block_start, end_row, wkey, sec_idx, batch_idx))

    if groups["running"]:
        sec_idx = len(pen.lines)
        _section(pen, "RUNNING")
        grouped_running = _group_by_delegation(groups["running"])
        for g_idx, (did, items) in enumerate(grouped_running):
            if len(items) == 1:
                worker = items[0]
                lead_idx = len(pen.lines)
                if g_idx:
                    pen.blank()
                is_sel = bool(selected_key and str(getattr(worker, "key", "")) == selected_key)
                _record_worker(
                    worker,
                    lambda w=worker, s=is_sel: _running_rows(pen, w, now, tabs, ascii_mode, selected=s),
                    lead_idx=lead_idx,
                    sec_idx=sec_idx,
                )
            else:
                lead_before_blank = len(pen.lines)
                if g_idx:
                    pen.blank()
                batch_idx = len(pen.lines)
                pen.line(("  %s%s%d tasks" % (did, sep, len(items)), (_fg(PALETTE.dim),)))
                for idx, worker in enumerate(items):
                    is_last = idx == len(items) - 1
                    branch = ("`- " if is_last else "|- ") if ascii_mode else ("\u2514\u2500 " if is_last else "\u251c\u2500 ")
                    d_lead = "      " if is_last else ("  |   " if ascii_mode else "  \u2502   ")
                    is_sel = bool(selected_key and str(getattr(worker, "key", "")) == selected_key)
                    _record_worker(
                        worker,
                        lambda w=worker, s=is_sel, b=branch, dl=d_lead: _running_rows(
                            pen, w, now, tabs, ascii_mode, selected=s, prefix=b, detail_lead=dl
                        ),
                        lead_idx=lead_before_blank if idx == 0 else len(pen.lines),
                        sec_idx=sec_idx,
                        batch_idx=batch_idx,
                    )
    else:
        pen.blank()
        pen.line(("  Nothing running.", ()))

    if groups["attention"]:
        sec_idx = len(pen.lines)
        _section(pen, "NEEDS ATTENTION")
        for index, worker in enumerate(groups["attention"]):
            lead_idx = len(pen.lines)
            if index:
                pen.blank()
            is_sel = bool(selected_key and str(getattr(worker, "key", "")) == selected_key)
            _record_worker(
                worker,
                lambda w=worker, s=is_sel: _attention_rows(pen, w, now, tabs, ascii_mode, selected=s),
                lead_idx=lead_idx,
                sec_idx=sec_idx,
            )

    footer_reserve = (2 + (1 if _clean(status_message) else 0)) if controls else 0

    recent = groups["recent"]
    if recent:
        limit = max(0, int(recent_rows))
        detail = True
        if height is not None:
            # History takes what is left: the section header (2 rows), the
            # "older" line (1), and any interactive footer come out first; live
            # sections are never trimmed, and a short pane drops the second line
            # of each row before it drops rows.
            left = int(height) - len(pen.lines) - 3 - footer_reserve
            detail = left >= 2 * min(limit, len(recent), 3)
            limit = max(0, min(limit, left // (2 if detail else 1)))
            spaced = detail and left >= 3 * min(limit, len(recent))
        else:
            spaced = False
        if limit:
            sec_idx = len(pen.lines)
            _section(pen, "RECENT")
            shown_recent = recent[:limit]
            grouped_recent = _group_by_delegation(shown_recent)
            rendered_recent = 0
            for g_idx, (did, items) in enumerate(grouped_recent):
                if len(items) == 1:
                    worker = items[0]
                    lead_idx = len(pen.lines)
                    if spaced and g_idx:
                        pen.blank()
                    is_sel = bool(selected_key and str(getattr(worker, "key", "")) == selected_key)
                    _record_worker(
                        worker,
                        lambda w=worker, d=detail, s=is_sel: _recent_rows(
                            pen, w, now, tabs, ascii_mode, d, selected=s
                        ),
                        lead_idx=lead_idx,
                        sec_idx=sec_idx,
                    )
                    rendered_recent += 1
                else:
                    lead_before_blank = len(pen.lines)
                    if spaced and g_idx:
                        pen.blank()
                    batch_idx = len(pen.lines)
                    pen.line(("  %s%s%d tasks" % (did, sep, len(items)), (_fg(PALETTE.dim),)))
                    for idx, worker in enumerate(items):
                        is_last = idx == len(items) - 1
                        branch = ("`- " if is_last else "|- ") if ascii_mode else ("\u2514\u2500 " if is_last else "\u251c\u2500 ")
                        d_lead = "      " if is_last else ("  |   " if ascii_mode else "  \u2502   ")
                        is_sel = bool(selected_key and str(getattr(worker, "key", "")) == selected_key)
                        _record_worker(
                            worker,
                            lambda w=worker, d=detail, s=is_sel, b=branch, dl=d_lead: _recent_rows(
                                pen, w, now, tabs, ascii_mode, d, selected=s, prefix=b, detail_lead=dl
                            ),
                            lead_idx=lead_before_blank if idx == 0 else len(pen.lines),
                            sec_idx=sec_idx,
                            batch_idx=batch_idx,
                        )
                        rendered_recent += 1
            hidden = len(recent) - rendered_recent
            if hidden > 0:
                pen.line(("    + %d older" % hidden, (_fg(243),)),
                         ("  (hermes-tmux status --all)" if pen.width >= 60 else "", (_fg(243),)))

    control_boxes: Dict[str, Tuple[int, int, int]] = {}
    if height is not None:
        footer_lines_needed = (1 + (1 if _clean(status_message) else 0)) if controls else 0
        footer_gap = 1 if controls else 0
        max_body = max(0, int(height) - footer_lines_needed - footer_gap)
        if len(pen.lines) > max_body and blocks:
            dropped = 0
            # Drop whole worker blocks from the bottom so we never slice mid-worker.
            while blocks and len(pen.lines) > (max_body - 1 if max_body >= 2 else max_body):
                b_start, _b_end, b_key, b_sec, b_batch = blocks.pop()
                pen.lines = pen.lines[:b_start]
                if b_key and b_key in worker_order:
                    # Remove last occurrence of b_key
                    for pos in range(len(worker_order) - 1, -1, -1):
                        if worker_order[pos] == b_key:
                            worker_order.pop(pos)
                            break
                dropped += 1
                # If that was the last worker under a section header, drop the section header too.
                if b_sec is not None and not any(blk[3] == b_sec for blk in blocks):
                    pen.lines = pen.lines[:b_sec]
            row_to_worker = {r: k for r, k in row_to_worker.items() if r <= len(pen.lines)}
            if dropped > 0 and len(pen.lines) < max_body:
                pen.line(("    + %d more" % dropped, (_fg(243),)))
    if controls:
        footer_lines_needed = 1 + (1 if _clean(status_message) else 0)
        if height is not None:
            if len(pen.lines) < max(0, int(height) - footer_lines_needed):
                pen.blank()
        else:
            pen.blank()
        control_boxes = _controls_footer(
            pen,
            has_workers=bool(worker_order),
            status_message=status_message,
            status_error=status_error,
        )

    lines = pen.lines
    if height is not None and len(lines) > int(height):
        lines = lines[:max(0, int(height))]
        row_to_worker = {r: k for r, k in row_to_worker.items() if r <= len(lines)}
        control_boxes = {
            act: box for act, box in control_boxes.items() if box[0] <= len(lines)
        }
    margin = max(0, (width - pen.width) // 2)
    if hit_map is not None:
        hit_map["worker_order"] = worker_order
        hit_map["row_to_worker"] = row_to_worker
        hit_map["has_live"] = bool(groups["running"])
        hit_map["controls"] = {
            act: (row, c1 + margin, c2 + margin)
            for act, (row, c1, c2) in control_boxes.items()
        }
    return "\n".join(_centre(lines, width, pen.width))


def render_empty(*, width: int = 110, height: Optional[int] = None,
                 live_root: Optional[str] = None,
                 note: str = "", colour: bool = False, session_label: str = "",
                 ascii_mode: bool = False, controls: bool = False,
                 status_message: str = "", status_error: bool = False,
                 hit_map: Optional[Dict[str, Any]] = None) -> str:
    """Render the block shown when no delegations are visible."""
    width = int(width) if isinstance(width, int) else 110
    content_width = WIDE_CONTENT_WIDTH if width >= 150 else MAX_CONTENT_WIDTH
    pen = _Pen(min(max(1, width), content_width), colour)
    _header(pen, {"running": 0, "stalled": 0, "attention": 0}, session_label, ascii_mode)
    pen.blank()
    headline = _clean(note)
    root = _clean(live_root) or "(unknown)"
    if headline:
        pen.line(("  " + headline, (BOLD, _fg(PALETTE.red))))
        pen.line(("  this is a reader failure, not an empty workspace", ()))
    else:
        pen.line(("  No delegations yet.", ()))
        pen.line(("  When Hermes delegates work, each worker gets its own tab here "
                  "and a row on this page.", (_fg(PALETTE.dim),)))
    pen.blank()
    pen.line(("  live root: " + root, (_fg(243),)))
    control_boxes: Dict[str, Tuple[int, int, int]] = {}
    if controls:
        footer_lines_needed = 1 + (1 if _clean(status_message) else 0)
        if height is not None:
            max_body = max(0, int(height) - footer_lines_needed - 1)
            if len(pen.lines) > max_body:
                pen.lines = pen.lines[:max_body]
            if len(pen.lines) < max(0, int(height) - footer_lines_needed):
                pen.blank()
        else:
            pen.blank()
        control_boxes = _controls_footer(
            pen,
            has_workers=False,
            status_message=status_message,
            status_error=status_error,
        )
    lines = pen.lines
    if height is not None and len(lines) > int(height):
        lines = lines[:max(0, int(height))]
        control_boxes = {
            act: box for act, box in control_boxes.items() if box[0] <= len(lines)
        }
    margin = max(0, (max(1, width) - pen.width) // 2)
    if hit_map is not None:
        hit_map["worker_order"] = []
        hit_map["row_to_worker"] = {}
        hit_map["has_live"] = False
        hit_map["controls"] = {
            act: (row, c1 + margin, c2 + margin)
            for act, (row, c1, c2) in control_boxes.items()
        }
    return "\n".join(_centre(lines, max(1, width), pen.width))
