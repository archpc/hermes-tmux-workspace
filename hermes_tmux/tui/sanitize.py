"""Terminal output sanitization for untrusted text.

Strips 7-bit and 8-bit escape sequences (CSI, OSC, DCS, APC, PM, SOS, 2-byte ESC),
C0 controls, DEL, C1 controls, bidi overrides, and invisible format characters.
"""

from __future__ import annotations

import re
from typing import Any

# 7-bit string-terminated sequences: OSC (\x1b]), DCS (\x1bP), SOS (\x1bX),
# PM (\x1b^), APC (\x1b_). Terminated by BEL (\x07), 7-bit ST (\x1b\\),
# 8-bit ST (\x9c), or line break / end-of-string if unterminated.
_ESC_STRING_SEQ = re.compile(
    r"\x1b[\]PX^_][^\x07\x1b\x9c\r\n]*(?:\x07|\x1b\\|\x9c)?"
)

# 8-bit C1 string-terminated sequences: DCS (\x90), SOS (\x98), OSC (\x9d),
# PM (\x9e), APC (\x9f).
_C1_STRING_SEQ = re.compile(
    r"[\x90\x98\x9d\x9e\x9f][^\x07\x1b\x9c\r\n]*(?:\x07|\x1b\\|\x9c)?"
)

# 7-bit CSI (\x1b[...) and 8-bit CSI (\x9b...).
_CSI_SEQ = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?")

# 2-byte ESC sequences (e.g. SS2/SS3/RIS/etc.) and any lone ESC.
_ESC_2BYTE = re.compile(r"\x1b[\x20-\x7e]?")

# C0 controls (excluding \t 0x09 and \n 0x0a), DEL (0x7f), and remaining C1 (0x80-0x9f).
_CTRL_KEEP_NL_TAB = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Bidi overrides: U+061C, U+200E, U+200F, U+202A..U+202E, U+2066..U+2069.
_BIDI = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")

# Invisible format characters:
# U+00AD, U+034F, U+180E, U+200B..U+200C, U+2060..U+2064, U+FEFF,
# U+FFF9..U+FFFB, U+E0000..U+E007F.
_INVISIBLE = re.compile(
    r"[\u00ad\u034f\u180e\u200b-\u200c\u2060-\u2064\ufeff\ufff9-\ufffb\U000e0000-\U000e007f]"
)

_WS = re.compile(r"\s+")


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    try:
        return str(value)
    except Exception:
        return ""


def defuse(value: Any, *, replacement: str = "") -> str:
    """Make untrusted text inert for terminal display while preserving ``\\n`` and ``\\t``."""
    text = _to_str(value)
    if not text:
        return ""
    # Strip string-terminated sequences first so payloads don't leak.
    text = _ESC_STRING_SEQ.sub(replacement, text)
    text = _C1_STRING_SEQ.sub(replacement, text)
    text = _CSI_SEQ.sub(replacement, text)
    text = _ESC_2BYTE.sub(replacement, text)
    text = _CTRL_KEEP_NL_TAB.sub(replacement, text)
    text = _BIDI.sub("", text)
    text = _INVISIBLE.sub("", text)
    return text


def sanitize_single_line(value: Any) -> str:
    """Defuse untrusted text and collapse all whitespace/newlines to a single line."""
    text = defuse(value)
    if not text:
        return ""
    return _WS.sub(" ", text).strip()


def sanitize_multiline(value: Any) -> str:
    """Defuse untrusted text while preserving line breaks."""
    raw = _to_str(value)
    if not raw:
        return ""
    # Normalize CRLF/CR before defuse so \r doesn't vanish leaving lines merged.
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = defuse(raw)
    lines = [line.replace("\t", "    ").rstrip() for line in text.split("\n")]
    return "\n".join(lines)


def draw_safe(value: Any, *, multiline: bool = False) -> str:
    """Sanitize arbitrary text for safe terminal rendering."""
    return sanitize_multiline(value) if multiline else sanitize_single_line(value)
