"""Unicode display-width calculation, ANSI-aware clipping, fitting, and prose wrapping."""

from __future__ import annotations

import re
import unicodedata
from typing import List

_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_ANSI_ANY_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_TRAILING_STOPWORDS = frozenset(
    {
        "and",
        "or",
        "of",
        "the",
        "a",
        "an",
        "to",
        "for",
        "in",
        "on",
        "with",
        "at",
        "by",
        "from",
        "that",
        "then",
    }
)


def _char_cells(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def cell_width(text: str) -> int:
    """Display columns ``text`` occupies in a monospace terminal."""
    if not text:
        return 0
    if text.isascii():
        return len(text)
    return sum(_char_cells(ch) for ch in text)


def visible_width(text: str) -> int:
    """Display columns of ``text`` after stripping ANSI CSI/SGR sequences."""
    if not text:
        return 0
    stripped = _ANSI_ANY_CSI_RE.sub("", text)
    return cell_width(stripped)


def take_cells(text: str, max_cells: int) -> str:
    """Longest prefix of ``text`` occupying at most ``max_cells`` terminal columns."""
    if max_cells <= 0 or not text:
        return ""
    if text.isascii():
        return text[:max_cells]
    used = 0
    out: List[str] = []
    for ch in text:
        w = _char_cells(ch)
        if used + w > max_cells:
            break
        used += w
        out.append(ch)
    return "".join(out)


def clip(text: str, width: int, ellipsis: str = "\u2026") -> str:
    """Clip plain ``text`` to ``width`` display columns, preferring a nearby word boundary."""
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    ell_w = cell_width(ellipsis)
    if width <= ell_w:
        return take_cells(ellipsis, width) if ell_w > width else ellipsis
    room = width - ell_w
    prefix = take_cells(text, room)
    next_is_space = len(text) > len(prefix) and text[len(prefix)] == " "
    cut = len(prefix) if next_is_space else prefix.rfind(" ")
    if cut < 0 or cell_width(prefix[:cut]) < room // 2:
        return prefix.rstrip(" ,;:-") + ellipsis
    words = prefix[:cut].split(" ")
    while len(words) > 1 and words[-1].lower() in _TRAILING_STOPWORDS:
        words.pop()
    return " ".join(words).rstrip(" ,;:-") + ellipsis


def fit(
    text: str,
    width: int,
    *,
    align: str = "left",
    pad: str = " ",
    ellipsis: str = "\u2026",
) -> str:
    """Clip ``text`` to ``width`` if wider, or pad to exact ``width`` display columns."""
    if width <= 0:
        return ""
    clipped = clip(text, width, ellipsis=ellipsis)
    w = cell_width(clipped)
    if w >= width:
        return clipped
    pad_char = pad[0] if pad else " "
    pad_w = max(1, cell_width(pad_char))
    missing = width - w
    if align == "right":
        return (pad_char * (missing // pad_w)) + clipped
    if align == "center":
        left_n = (missing // 2) // pad_w
        right_n = (missing - left_n * pad_w) // pad_w
        return (pad_char * left_n) + clipped + (pad_char * right_n)
    return clipped + (pad_char * (missing // pad_w))


def clip_ansi(text: str, width: int, ellipsis: str = "\u2026") -> str:
    """Clip ``text`` (possibly containing ANSI CSI/SGR) to ``width`` visible columns.

    Preserves ANSI sequences up to the cut point and appends ``\\x1b[0m`` if
    any SGR styling was active when clipped.
    """
    if width <= 0:
        return ""
    if visible_width(text) <= width:
        return text
    ell_w = cell_width(ellipsis)
    if width <= ell_w:
        return take_cells(ellipsis, width)
    budget = width - ell_w
    used = 0
    out: List[str] = []
    saw_sgr = False
    active_sgr = False
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\x1b":
            m = _ANSI_ANY_CSI_RE.match(text, i)
            if m:
                seq = m.group(0)
                out.append(seq)
                if seq.endswith("m"):
                    saw_sgr = True
                    active_sgr = seq not in ("\x1b[0m", "\x1b[m")
                i = m.end()
                continue
        ch = text[i]
        cw = _char_cells(ch)
        if used + cw > budget:
            break
        out.append(ch)
        used += cw
        i += 1
    out.append(ellipsis)
    if saw_sgr and active_sgr:
        out.append("\x1b[0m")
    return "".join(out)


def wrap_prose(text: str, width: int) -> List[str]:
    """Wrap prose text to at most ``width`` display columns per line."""
    width = max(1, int(width))
    if not text:
        return [""]
    lines: List[str] = []
    for para in text.split("\n"):
        words = para.split(" ")
        if not words or para == "":
            lines.append("")
            continue
        current = ""
        current_w = 0
        for word in words:
            ww = cell_width(word)
            if not current:
                if ww <= width:
                    current = word
                    current_w = ww
                else:
                    # Hard-break oversized word
                    rest = word
                    while rest:
                        chunk = take_cells(rest, width)
                        if not chunk:
                            chunk = rest[0]
                        rest = rest[len(chunk):]
                        if rest:
                            lines.append(chunk)
                        else:
                            current = chunk
                            current_w = cell_width(chunk)
            elif current_w + 1 + ww <= width:
                current = current + " " + word
                current_w += 1 + ww
            else:
                lines.append(current)
                if ww <= width:
                    current = word
                    current_w = ww
                else:
                    current = ""
                    current_w = 0
                    rest = word
                    while rest:
                        chunk = take_cells(rest, width)
                        if not chunk:
                            chunk = rest[0]
                        rest = rest[len(chunk):]
                        if rest:
                            lines.append(chunk)
                        else:
                            current = chunk
                            current_w = cell_width(chunk)
        lines.append(current)
    return lines
