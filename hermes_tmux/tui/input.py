"""Incremental terminal input parser for keys, navigation, Ctrl chords, and SGR mouse."""

from __future__ import annotations

import codecs
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import re

_SGR_MOUSE_RE = re.compile(r"^<(\d+);(\d+);(\d+)([Mm])$")

_CSI_TILDE_MAP: Dict[str, str] = {
    "1": "home",
    "2": "insert",
    "3": "delete",
    "4": "end",
    "5": "pgup",
    "6": "pgdn",
    "7": "home",
    "8": "end",
    "15": "f5",
    "17": "f6",
    "18": "f7",
    "19": "f8",
    "20": "f9",
    "21": "f10",
    "23": "f11",
    "24": "f12",
}

_CSI_LETTER_MAP: Dict[str, str] = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "F": "end",
    "H": "home",
}

_SS3_MAP: Dict[str, str] = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "F": "end",
    "H": "home",
    "P": "f1",
    "Q": "f2",
    "R": "f3",
    "S": "f4",
}


@dataclass(frozen=True)
class KeyEvent:
    """Normalized terminal input event."""

    kind: str  # "key" or "mouse"
    key: str
    char: str = ""
    ctrl: bool = False
    alt: bool = False
    shift: bool = False
    mouse_action: str = ""
    col: int = 0
    row: int = 0


class InputParser:
    """Incremental parser for UTF-8 keys, arrows, Ctrl chords, and optional SGR 1006 mouse.

    Safely drains unknown CSI, SS3, OSC, DCS, SOS, PM, and APC sequences so
    terminal responses or unsupported keys never misfire single-letter commands.
    """

    _STRING_INTRODUCERS = frozenset(("]", "P", "X", "^", "_"))
    _MAX_SEQ = 512

    def __init__(self, *, mouse: bool = False, esc_timeout_s: float = 0.05) -> None:
        self.mouse = bool(mouse)
        self.esc_timeout_s = float(esc_timeout_s)
        self._decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        self._buf = ""
        self._esc_at = 0.0

    def flush(self, *, force: bool = False, now: Optional[float] = None) -> List[KeyEvent]:
        """Flush a pending lone ESC if ``esc_timeout_s`` has elapsed (or ``force=True``)."""
        if self._buf != "\x1b":
            return []
        t = time.monotonic() if now is None else float(now)
        if force or (t - self._esc_at) >= self.esc_timeout_s:
            self._buf = ""
            return [KeyEvent(kind="key", key="esc")]
        return []

    def feed(self, data: bytes, *, now: Optional[float] = None) -> List[KeyEvent]:
        """Feed raw bytes from stdin and return parsed ``KeyEvent`` objects."""
        t = time.monotonic() if now is None else float(now)
        events: List[KeyEvent] = []
        if self._buf == "\x1b" and (t - self._esc_at) >= self.esc_timeout_s:
            self._buf = ""
            events.append(KeyEvent(kind="key", key="esc"))

        if data:
            self._buf += self._decoder.decode(data, final=False)

        buf = self._buf
        i = 0
        n = len(buf)
        while i < n:
            ch = buf[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self._esc_at = t
                    break  # wait for next byte or timeout
                nxt = buf[i + 1]
                if nxt == "[":
                    j = i + 2
                    while j < n and not ("@" <= buf[j] <= "~"):
                        j += 1
                    if j >= n:
                        if n - i > 64:
                            i += 2  # drop malformed runaway CSI
                            continue
                        break  # wait for final byte
                    body = buf[i + 2 : j]
                    final = buf[j]
                    i = j + 1
                    ev = self._parse_csi(body, final)
                    if ev is not None:
                        events.append(ev)
                    continue

                if nxt == "O":
                    if i + 2 >= n:
                        break
                    final = buf[i + 2]
                    i += 3
                    mapped = _SS3_MAP.get(final)
                    if mapped:
                        events.append(KeyEvent(kind="key", key=mapped))
                    continue

                if nxt in self._STRING_INTRODUCERS:
                    j = i + 2
                    end_pos = -1
                    while j < n:
                        if buf[j] == "\x07":
                            end_pos = j + 1
                            break
                        if buf[j] == "\x1b":
                            if j + 1 >= n:
                                break
                            if buf[j + 1] == "\\":
                                end_pos = j + 2
                                break
                        j += 1
                    if end_pos != -1:
                        i = end_pos
                        continue
                    if n - i > self._MAX_SEQ:
                        i = n
                        break
                    break  # wait for BEL or ST

                # Alt+key or unknown 2-byte ESC sequence: consume both so key doesn't misfire.
                i += 2
                continue

            if ch in ("\r", "\n"):
                if ch == "\r" and i + 1 < n and buf[i + 1] == "\n":
                    i += 1
                events.append(KeyEvent(kind="key", key="enter", char="\n"))
                i += 1
                continue

            if ch == "\t":
                events.append(KeyEvent(kind="key", key="tab", char="\t"))
                i += 1
                continue

            if ch in ("\x7f", "\x08"):
                events.append(KeyEvent(kind="key", key="backspace"))
                i += 1
                continue

            code = ord(ch)
            if 1 <= code <= 26:
                letter = chr(ord("a") + code - 1)
                events.append(KeyEvent(kind="key", key="ctrl-%s" % letter, ctrl=True))
                i += 1
                continue

            if code < 32:
                i += 1
                continue

            # Printable character (case-sensitive!)
            events.append(KeyEvent(kind="key", key=ch, char=ch, shift=ch.isupper()))
            i += 1

        self._buf = buf[i:]
        return events

    def _parse_csi(self, body: str, final: str) -> Optional[KeyEvent]:
        if final in ("M", "m") and body.startswith("<"):
            if not self.mouse:
                return None
            m = _SGR_MOUSE_RE.match(body + final)
            if not m:
                return None
            btn, col, row, kind = (
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                m.group(4),
            )
            if kind == "m":
                return KeyEvent(
                    kind="mouse",
                    key="mouse_release",
                    mouse_action="release",
                    col=col,
                    row=row,
                )
            if btn == 64:
                return KeyEvent(
                    kind="mouse",
                    key="wheel_up",
                    mouse_action="wheel_up",
                    col=col,
                    row=row,
                )
            if btn == 65:
                return KeyEvent(
                    kind="mouse",
                    key="wheel_down",
                    mouse_action="wheel_down",
                    col=col,
                    row=row,
                )
            if btn & 32:
                return KeyEvent(
                    kind="mouse",
                    key="mouse_drag",
                    mouse_action="drag",
                    col=col,
                    row=row,
                )
            return KeyEvent(
                kind="mouse",
                key="mouse_click",
                mouse_action="click",
                col=col,
                row=row,
            )

        if final == "Z" and not body:
            return KeyEvent(kind="key", key="shift-tab", shift=True)

        if final in _CSI_LETTER_MAP:
            if not body:
                return KeyEvent(kind="key", key=_CSI_LETTER_MAP[final])
            # Modified CSI like "1;5A" (Ctrl-Up) or "1;2A" (Shift-Up)
            parts = body.split(";")
            if len(parts) == 2 and parts[0] == "1" and parts[1].isdigit():
                mod = max(0, int(parts[1]) - 1)
                return KeyEvent(
                    kind="key",
                    key=_CSI_LETTER_MAP[final],
                    shift=bool(mod & 1),
                    alt=bool(mod & 2),
                    ctrl=bool(mod & 4),
                )
            return None

        if final == "~":
            key_num = body.split(";", 1)[0]
            mapped = _CSI_TILDE_MAP.get(key_num)
            if mapped:
                mod = 0
                if ";" in body:
                    mod_s = body.split(";", 1)[1]
                    if mod_s.isdigit():
                        mod = max(0, int(mod_s) - 1)
                return KeyEvent(
                    kind="key",
                    key=mapped,
                    shift=bool(mod & 1),
                    alt=bool(mod & 2),
                    ctrl=bool(mod & 4),
                )
            return None

        return None
