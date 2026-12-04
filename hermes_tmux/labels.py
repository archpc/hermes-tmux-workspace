"""Human-readable names and state vocabulary shared by every surface.

One place decides how a worker is named and which glyph and colour its state
gets, so the tab, the pane header, the overview and the transcript never
disagree. Nothing here classifies work: a title is the first clause of the goal
the parent wrote, verbatim.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, Optional, Tuple

from .tui import sanitize as _tui_sanitize
from .tui import tokens as _tui_tokens
from .tui import width as _tui_width

#: Longest window name. The status line shows less of it when space is short.
TAB_LABEL_WIDTH = 28

_ARTICLES = {"the", "a", "an", "please"}
_CLAUSE_BREAKS = (". ", " \u2014 ", " -- ", " - ", ": ", "\n")
_WS = re.compile(r"\s+")
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

#: state -> (unicode glyph, ascii glyph, 256-colour index, word)
_STATES: Dict[str, Tuple[str, str, int, str]] = {
    "run": ("\u25cf", "*", _tui_tokens.PALETTE.green, "RUNNING"),
    "stall": ("\u25d0", "~", _tui_tokens.PALETTE.amber, "SILENT"),
    "done": ("\u2713", "+", _tui_tokens.PALETTE.dim, "DONE"),
    "fail": ("\u2717", "x", _tui_tokens.PALETTE.red, "FAILED"),
    "other": ("\u00b7", ".", _tui_tokens.PALETTE.dim, "UNKNOWN"),
}


def ascii_only(environ=None) -> bool:
    """True when glyphs must stay ASCII: forced, or the locale is not UTF-8."""
    env = os.environ if environ is None else environ
    forced = (env.get("HERMES_TMUX_ASCII") or "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    for name in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = env.get(name)
        if value:
            return "utf-8" not in value.lower() and "utf8" not in value.lower()
    return False


def state_kind(label: str) -> str:
    """Collapse a display state to one of run / stall / done / fail / other."""
    return label if label in ("run", "stall", "done", "fail") else "other"


def glyph(kind: str, ascii_mode: bool = False) -> str:
    entry = _STATES.get(kind, _STATES["other"])
    return entry[1] if ascii_mode else entry[0]


def colour(kind: str) -> int:
    return _STATES.get(kind, _STATES["other"])[2]


def word(kind: str) -> str:
    return _STATES.get(kind, _STATES["other"])[3]


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    try:
        return str(value)
    except Exception:
        return ""


def clean(value: Any) -> str:
    """One line of text: control characters and runs of whitespace collapsed."""
    return _WS.sub(" ", _CTRL.sub(" ", _text(value))).strip()


def defuse(value: Any) -> str:
    """Make transcript text inert before it reaches a terminal.

    Delegates to ``hermes_tmux.tui.sanitize.defuse`` with space replacement for
    escape sequences and C0/C1 controls (dropping bidi/invisible format chars)
    so 7-bit/8-bit escapes are stripped consistently while preserving word
    boundaries in transcripts. Tabs and newlines survive; ``clean`` is still
    the one-line normaliser.
    """
    return _tui_sanitize.defuse(value, replacement=" ")


def title(goal: Any) -> str:
    """The first clause of a goal: what the parent asked for, in its words."""
    raw = _text(goal)
    best = len(raw)
    for mark in _CLAUSE_BREAKS:
        at = raw.find(mark)
        # A break in the first few characters ("Fix: ...") is a prefix, not the
        # end of the thought; cutting there would leave a one-word title.
        if 12 <= at < best:
            best = at
    text = clean(defuse(raw[:best])).rstrip(".:;,")
    return text or "(no goal recorded)"


def cell_width(text: str) -> int:
    """Display columns ``text`` occupies in a monospace terminal."""
    return _tui_width.cell_width(text)


def take_cells(text: str, max_cells: int) -> str:
    """Longest prefix of ``text`` occupying at most ``max_cells`` terminal columns."""
    return _tui_width.take_cells(text, max_cells)


def clip(text: str, width: int, ellipsis: str = "\u2026") -> str:
    """Clip to ``width`` display columns, at a word boundary when one is close."""
    if width <= 0:
        return ""
    if width <= cell_width(ellipsis):
        return take_cells(text, width)
    return _tui_width.clip(text, width, ellipsis)


def _label_words(goal: Any) -> list:
    """Title words for a tab: no articles, a path reduced to its last part."""
    words = []
    for word in title(goal).split(" "):
        word = word.strip("`'\"").replace("#", "")
        if "/" in word.strip("/"):
            word = word.rstrip("/").rsplit("/", 1)[-1]
        if word and word.lower() not in _ARTICLES:
            words.append(word)
    return words or [title(goal).replace("#", "")]


def tab_label(goal: Any, siblings: Iterable[Any] = (), width: int = TAB_LABEL_WIDTH,
              ascii_mode: bool = False) -> str:
    """Window name for a worker, decided once and never changed.

    ``siblings`` are the goals of the other tasks dispatched with this one.
    Sibling tasks often open with the same words ("Implement state.py",
    "Implement render.py"), and a narrow tab shows only the opening, so the
    words every sibling shares at the front are dropped: what is left starts
    with what tells the tabs apart. The sibling set is fixed at dispatch, so
    the name is stable. The status line truncates this name to fit; the window
    is not renamed when the terminal is resized.
    """
    words = _label_words(goal)
    others = [_label_words(other) for other in siblings]
    others = [ws for ws in others if ws != words]
    shared = 0
    while others and len(words) > shared + 1 and all(
            len(ws) > shared and ws[shared].lower() == words[shared].lower() for ws in others):
        shared += 1
    return clip(" ".join(words[shared:]), width, "..." if ascii_mode else "\u2026")


def model_short(model: Optional[str]) -> str:
    """Provider prefix removed: the provider's own model id, otherwise verbatim.

    A trailing suffix is part of the model's identity, not decoration:
    ``-1017`` is a different Nous SKU (different host and price) from
    ``deepseek-v4.1-flash``, and ``-20250929`` is the only thing telling two
    snapshots apart. Stripping either would print two different routes under one
    name, so only the transport prefix is dropped.
    """
    text = clean(model)
    if not text:
        return "?"
    return text.rsplit("/", 1)[-1] or text


def duration(seconds: Optional[float]) -> str:
    """Compact duration: 38s, 2m14s, 1h05m."""
    if seconds is None:
        return "?"
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        return "?"
    if total < 60:
        return "%ds" % total
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return "%dm%02ds" % (minutes, secs) if total < 600 else "%dm" % minutes
    hours, rest = divmod(total, 3600)
    return "%dh%02dm" % (hours, rest // 60)


_ERROR_FIELD = re.compile(r'"error":\s*"(?P<text>.+?)"\s*(?:[,}]|$)')
_RESULT_HEAD = re.compile(r"^\S+\s+ERROR\s+[\d.]+s:\s*")


def error_text(raw: Any) -> str:
    """The message inside a failed tool result, when the payload names one.

    A failed result is written as ``tool ERROR 0.4s: {"output": "", ...,
    "error": "<message>"}``. The message is what a reader needs; the JSON
    around it stays in the transcript file. Falls back to the raw text.
    """
    text = "" if raw is None else str(raw)
    named = _ERROR_FIELD.search(text)
    if named:
        return clean(named.group("text").replace('\\"', '"').replace("\\n", " "))
    text = _RESULT_HEAD.sub("", text)
    text = re.sub(r'^\{"[A-Za-z_]+":\s*"', "", text)
    text = re.sub(r'",\s*"exit_code".*$', "", text)
    return clean(text.replace("\\n", " ").replace('\\"', '"'))


def tmux_escape(text: str) -> str:
    """Make arbitrary text inert inside a tmux format string.

    ``#`` introduces formats and styles; ``,`` and ``}`` end a branch when the
    text sits inside a conditional.
    """
    return text.replace("#", "##").replace(",", "#,").replace("}", "#}")
