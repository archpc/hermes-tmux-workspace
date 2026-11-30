"""Shared design tokens, palette, glyphs, and semantic state vocabulary.

Zero third-party dependencies. Independently importable without tmux.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

TUI_CONTRACT_VERSION = "1.0.0"


@dataclass(frozen=True)
class Palette:
    """Shared 256-color palette across all Hermes tmux TUI surfaces."""

    primary: Optional[int] = None
    dim: int = 244
    grey: int = 240
    blue: int = 39
    green: int = 114
    amber: int = 214
    red: int = 203
    selected_bg: int = 238

    def color(self, name: str) -> Optional[int]:
        if hasattr(self, name):
            return getattr(self, name)
        return None


PALETTE = Palette()


@dataclass(frozen=True)
class GlyphSet:
    """UI chrome and tree/progress glyphs with ASCII fallbacks."""

    ellipsis: str
    bullet: str
    arrow_right: str
    check: str
    cross: str
    bar_full: str
    bar_empty: str
    tree_branch: str
    tree_last: str
    tree_vert: str
    tree_empty: str
    rule: str
    cursor: str
    input_cursor: str
    mid_dot: str


UNICODE_GLYPHS = GlyphSet(
    ellipsis="\u2026",
    bullet="\u25b8",
    arrow_right="\u2192",
    check="\u2713",
    cross="\u2717",
    bar_full="\u2588",
    bar_empty="\u2591",
    tree_branch="\u251c\u2500 ",
    tree_last="\u2514\u2500 ",
    tree_vert="\u2502  ",
    tree_empty="   ",
    rule="\u2500",
    cursor="\u25b8",
    input_cursor="\u258f",
    mid_dot="\u00b7",
)

ASCII_GLYPHS = GlyphSet(
    ellipsis="...",
    bullet=">",
    arrow_right="->",
    check="+",
    cross="x",
    bar_full="#",
    bar_empty="-",
    tree_branch="|- ",
    tree_last="\\- ",
    tree_vert="|  ",
    tree_empty="   ",
    rule="-",
    cursor=">",
    input_cursor="|",
    mid_dot="|",
)


def glyphs(ascii_mode: bool = False) -> GlyphSet:
    return ASCII_GLYPHS if ascii_mode else UNICODE_GLYPHS


@dataclass(frozen=True)
class StateToken:
    """Semantic state presentation token."""

    name: str
    unicode_glyph: str
    ascii_glyph: str
    color_name: str
    color_index: Optional[int]
    label: str

    def glyph(self, ascii_mode: bool = False) -> str:
        return self.ascii_glyph if ascii_mode else self.unicode_glyph


STATES: Dict[str, StateToken] = {
    "healthy": StateToken("healthy", "\u25cf", "*", "green", PALETTE.green, "RUN "),
    "starting": StateToken("starting", "\u25cc", "+", "blue", PALETTE.blue, "STRT"),
    "draining": StateToken("draining", "\u25d4", "~", "amber", PALETTE.amber, "DRN "),
    "stale": StateToken("stale", "\u25d0", "~", "amber", PALETTE.amber, "STAL"),
    "orphan": StateToken("orphan", "\u25b2", "!", "amber", PALETTE.amber, "ORPH"),
    "unhealthy": StateToken("unhealthy", "\u2717", "x", "red", PALETTE.red, "UNHL"),
    "exited": StateToken("exited", "\u25cb", "o", "dim", PALETTE.dim, "EXIT"),
    "unknown": StateToken("unknown", "\u00b7", ".", "dim", PALETTE.dim, "UNKN"),
}

_STATE_ALIASES: Dict[str, str] = {
    "run": "healthy",
    "running": "healthy",
    "active": "healthy",
    "ok": "healthy",
    "start": "starting",
    "booting": "starting",
    "init": "starting",
    "drain": "draining",
    "stopping": "draining",
    "stall": "stale",
    "stalled": "stale",
    "silent": "stale",
    "orphaned": "orphan",
    "fail": "unhealthy",
    "failed": "unhealthy",
    "error": "unhealthy",
    "errored": "unhealthy",
    "crashed": "unhealthy",
    "done": "exited",
    "completed": "exited",
    "success": "exited",
    "stopped": "exited",
    "exit": "exited",
    "other": "unknown",
}


def resolve_state(state: Optional[str]) -> StateToken:
    """Resolve a state name or alias to its canonical StateToken."""
    if not state:
        return STATES["unknown"]
    key = str(state).strip().lower()
    if key in STATES:
        return STATES[key]
    canonical = _STATE_ALIASES.get(key)
    if canonical is not None:
        return STATES[canonical]
    return STATES["unknown"]


def sgr(
    text: str,
    fg: Optional[int] = None,
    bg: Optional[int] = None,
    *,
    bold: bool = False,
    dim: bool = False,
    italic: bool = False,
    underline: bool = False,
    reverse: bool = False,
    enabled: bool = True,
) -> str:
    """Wrap ``text`` in ANSI SGR 256-color/attribute codes when ``enabled`` is True."""
    if not enabled or not text:
        return text
    codes = []
    if bold:
        codes.append("1")
    if dim:
        codes.append("2")
    if italic:
        codes.append("3")
    if underline:
        codes.append("4")
    if reverse:
        codes.append("7")
    if fg is not None:
        codes.append("38;5;%d" % int(fg))
    if bg is not None:
        codes.append("48;5;%d" % int(bg))
    if not codes:
        return text
    return "\033[%sm%s\033[0m" % (";".join(codes), text)


def color_enabled(
    environ: Optional[Mapping[str, str]] = None,
    stream: Any = None,
    *,
    no_color: bool = False,
) -> bool:
    """Return True if ANSI color output is permitted.

    ``ascii_mode`` (``HERMES_TMUX_ASCII=1``) NEVER disables color.
    Color is disabled only by ``no_color=True``, non-empty ``NO_COLOR``,
    ``TERM=dumb``, or an explicitly passed non-TTY ``stream``.
    """
    if no_color:
        return False
    env = os.environ if environ is None else environ
    if env.get("NO_COLOR"):
        return False
    if (env.get("TERM") or "").strip().lower() == "dumb":
        return False
    if stream is not None:
        try:
            return bool(stream.isatty())
        except (AttributeError, ValueError):
            return False
    return True


def ascii_enabled(
    environ: Optional[Mapping[str, str]] = None,
    *,
    ascii_mode: Optional[bool] = None,
) -> bool:
    """Return True when glyphs must stay ASCII (forced or non-UTF-8 locale)."""
    if ascii_mode is not None:
        return bool(ascii_mode)
    env = os.environ if environ is None else environ
    forced = (env.get("HERMES_TMUX_ASCII") or "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    for name in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = env.get(name)
        if value:
            low = value.lower()
            return "utf-8" not in low and "utf8" not in low
    return False


def load_contract_tokens(
    contract_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Return the TUI contract tokens dictionary, optionally loading overrides from JSON."""
    data: Dict[str, Any] = {
        "schema_version": TUI_CONTRACT_VERSION,
        "palette": {
            "primary": PALETTE.primary,
            "dim": PALETTE.dim,
            "grey": PALETTE.grey,
            "blue": PALETTE.blue,
            "green": PALETTE.green,
            "amber": PALETTE.amber,
            "red": PALETTE.red,
            "selected_bg": PALETTE.selected_bg,
        },
        "states": {
            name: {
                "unicode": tok.unicode_glyph,
                "ascii": tok.ascii_glyph,
                "color": tok.color_name,
                "label": tok.label,
            }
            for name, tok in STATES.items()
        },
    }
    if contract_path is not None:
        p = Path(contract_path)
        if p.is_file():
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
    return data
