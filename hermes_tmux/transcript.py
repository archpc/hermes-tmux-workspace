"""Readable live view of one worker transcript.

``hermes-tmux tail LOG`` prints the transcript that Hermes writes for a
subagent and keeps following it. It replaces a bare ``tail -F`` in worker
panes: the file on disk is still the only source, every event is shown in the
order it was written, and nothing is summarised or invented. What changes is
presentation: colour by event type, tool calls and results reduced to one
line, blank lines around what the worker said, and the two places where the
writer repeats itself (the ``think`` preview of an ``assistant`` message, the
``start`` copy of the goal) collapsed.

Each event is written as ONE terminal line and left to the terminal to wrap.
That is deliberate: tmux re-wraps soft-wrapped lines when a pane is resized,
so a transcript stays readable across full, half and quarter-screen clients
without this process redrawing anything, and the reader's scroll position is
never disturbed. Only the one-line entries are fitted to the pane, at the
width it has when they are printed.

Long entries are clipped with an explicit ``(+N chars)`` marker and the path of
the full transcript is printed first, so a reader always knows there is more
and where it is. Lines that are not events are shown as written.
``HERMES_TMUX_TRANSCRIPT=raw`` restores plain ``tail -F``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import labels

_EVENT_RE = re.compile(
    r"^(?P<ts>\d{2}:\d{2}:\d{2})\s+(?P<role>[A-Za-z_][A-Za-z0-9_]*)\s*\|\s?(?P<text>.*)$"
)
_RESULT_RE = re.compile(r"^(?P<tool>\S+)\s+(?P<status>ok|ERROR)\s+(?P<dur>[\d.]+s)?:?\s*(?P<body>.*)$")
_PAYLOAD_PREFIX = re.compile(r'^\{"[A-Za-z_]+":\s*"?')
_FINAL_KV = re.compile(r"(\w+)=(\S+)")
_HEADER_RE = re.compile(
    r"^(=+( Hermes subagent live transcript =+)?|delegation: .*|goal: .*|started: .*"
    r"|session: .*|\(append-only; .*)\s*$")
_POLL_S = 1.0
_PANE_CHECK_S = 20.0
#: Columns left free at the end of a fitted line. A pane is often created a
#: column or two wider than the client that later shows it; without the margin
#: every fitted line then wraps a single character onto a line of its own.
_MARGIN = 2

#: Characters shown per event type before clipping. What the worker said is
#: the substance of a transcript and gets room; a tool call or result is
#: evidence that something happened and gets one line (fitted to the pane).
_MAX_CHARS = {"assistant": 4000, "think": 240, "goal": 700, "context": 320,
              "error": 480, "other": 480}


class Style:
    """ANSI styling that degrades to nothing."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def __call__(self, text: str, *codes: str) -> str:
        if not self.enabled or not codes or not text:
            return text
        return "\033[%sm%s\033[0m" % (";".join(codes), text)

    @staticmethod
    def fg(index: int) -> str:
        return "38;5;%d" % index


DIM, BOLD, ITALIC = "2", "1", "3"


def colour_enabled(environ=None, stream=None) -> bool:
    env = os.environ if environ is None else environ
    if env.get("NO_COLOR"):
        return False
    if (env.get("TERM") or "") == "dumb":
        return False
    stream = sys.stdout if stream is None else stream
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _limit(text: str, limit: int, ellipsis: str) -> str:
    """Clip to ``limit`` characters with an explicit count of what is hidden."""
    if limit <= 0 or len(text) <= limit:
        return text
    return "%s %s(+%d chars)" % (text[:limit].rstrip(), ellipsis, len(text) - limit)


def _payload_preview(body: str, ascii_mode: bool) -> str:
    """One readable line from a tool result payload.

    Results are written as a JSON object cut off mid-string, so they cannot be
    parsed; the common ``{"output": "`` opener is dropped and escaped newlines
    become a visible break mark instead of a literal backslash-n.
    """
    text = _PAYLOAD_PREFIX.sub("", body.strip(), count=1)
    mark = " / " if ascii_mode else " \u23ce "
    text = text.replace("\\r\\n", mark).replace("\\n", mark).replace("\\r", " ")
    text = text.replace('\\"', '"').replace("\\t", " ")
    return labels.clean(text)


class Formatter:
    """Turns transcript lines into display lines. Holds one line of lookahead.

    The writer emits a ``think`` line that is the first 80 characters of the
    ``assistant`` line that follows it. Showing both doubles the transcript, so
    a ``think`` is held until the next line shows whether it was a preview.
    """

    def __init__(self, width: int = 100, colour: bool = False,
                 ascii_mode: bool = False) -> None:
        self.width = max(20, int(width))
        self.style = Style(colour)
        self.ascii = ascii_mode
        self.ellipsis = "..." if ascii_mode else "\u2026"
        self._held: Optional[Dict[str, str]] = None
        self._goal_shown = False
        self._final_status = ""
        self._seen_event = False
        self._saw_assistant = False
        self._last_assistant = ""

    # -- public -------------------------------------------------------------

    def feed(self, line: str) -> List[str]:
        line = line.rstrip("\r\n")
        # Transcript text is untrusted (tool output, quoted files, a model's
        # answer). Nothing below is safe on a raw ESC/OSC byte: one OSC 52 in a
        # line would set the reader's clipboard, and CSI can clear the pane.
        line = labels.defuse(line)
        match = _EVENT_RE.match(line)
        if match is None:
            out = self.flush()
            # The fixed file header (title, ids, goal, rule) repeats what the
            # pane header and the kickoff event already say. Any OTHER line
            # that is not an event is shown as written: a malformed or foreign
            # line is evidence, and hiding it would make the view lie by
            # omission.
            if not self._seen_event and _HEADER_RE.match(line):
                return out
            if line.strip():
                out.append(self._line("", "", line.strip(), "other", DIM))
            return out
        self._seen_event = True
        event = {"ts": match.group("ts"), "role": match.group("role").lower(),
                 "text": match.group("text").strip()}
        out: List[str] = []
        if self._held is not None:
            held, self._held = self._held, None
            preview = held["text"].rstrip(".\u2026 ")
            if not (event["role"] == "assistant" and event["text"].startswith(preview)):
                out.extend(self._render(held))
        if event["role"] == "think":
            self._held = event
            return out
        out.extend(self._render(event))
        return out

    def flush(self) -> List[str]:
        """Emit a held ``think`` line (nothing followed it in time)."""
        if self._held is None:
            return []
        held, self._held = self._held, None
        return self._render(held)

    @property
    def has_pending(self) -> bool:
        """True while a ``think`` preview line is buffered and would flush.

        The follow loop's only reason to keep a sub-minute timer is this state:
        a writer that stops mid-preview leaves a line that must be released.
        With nothing buffered there is nothing to release, so the loop can block
        on file events alone.
        """
        return self._held is not None

    # -- rendering ----------------------------------------------------------

    def _fit(self, text: str, room: int) -> str:
        """Clip to ``room`` display columns. Never wider, and never a half-written marker.

        The count of hidden characters is shown when it fits whole; in a pane
        too narrow for that, a bare ellipsis says the entry was clipped.
        """
        room = max(0, room)
        if labels.cell_width(text) <= room:
            return text
        ell_w = labels.cell_width(self.ellipsis)
        # Estimate hidden char count from initial slice, then refine once so the
        # marker's own width is accounted for cleanly.
        rough_prefix = labels.take_cells(text, room)
        tail = " %s(+%d chars)" % (self.ellipsis, max(1, len(text) - len(rough_prefix)))
        tail_w = labels.cell_width(tail)
        if room >= tail_w + 4:
            kept = labels.take_cells(text, room - tail_w).rstrip()
            tail = " %s(+%d chars)" % (self.ellipsis, max(1, len(text) - len(kept)))
            while labels.cell_width(kept) + labels.cell_width(tail) > room and kept:
                kept = kept[:-1].rstrip()
                tail = " %s(+%d chars)" % (self.ellipsis, max(1, len(text) - len(kept)))
            return kept + tail
        if room <= ell_w:
            return self.ellipsis        # clipping is always marked, even with no room
        return labels.take_cells(text, room - ell_w).rstrip() + self.ellipsis

    def _line(self, ts: str, marker: str, text: str, kind: str, *codes: str,
              marker_codes: Optional[List[str]] = None, fit: bool = False) -> str:
        """One event as one terminal line: dim time, marker, text."""
        s = self.style
        lead = (ts + "  ") if ts else ""
        if fit:
            text = self._fit(text, self.width - _MARGIN - labels.cell_width(lead) - labels.cell_width(marker))
        else:
            text = _limit(text, _MAX_CHARS.get(kind, 480), self.ellipsis)
        return (s(lead, DIM) + s(marker, *(marker_codes or list(codes)))
                + s(text, *codes))

    def _render(self, event: Dict[str, str]) -> List[str]:
        s = self.style
        role, ts, text = event["role"], event["ts"], event["text"]
        bullet = "> " if self.ascii else "\u25b8 "

        if role == "user":
            return self._render_kickoff(ts, text)
        if role == "start":
            return [] if self._goal_shown else [self._line(ts, "TASK  ", text, "goal", BOLD), ""]
        if role == "assistant":
            self._saw_assistant = True
            self._last_assistant = text
            return ["", self._line(ts, "", text, "assistant"), ""]
        if role == "think":
            return [self._line(ts, "", text, "think", DIM, ITALIC)]
        if role == "tool":
            call = text[3:].strip() if text.startswith("-> ") else text
            name, paren, rest = call.partition("(")
            lead = len(ts) + 2 + len(bullet)
            args = self._fit(paren + rest, self.width - _MARGIN - lead - len(name))
            return [s(ts + "  ", DIM) + s(bullet, Style.fg(39))
                    + s(name, BOLD, Style.fg(39)) + args]
        if role == "result":
            return self._render_result(ts, text)
        if role == "final":
            return self._render_final(ts, text)
        return [self._line(ts, role + "  ", text, "other", DIM)]

    def _render_kickoff(self, ts: str, text: str) -> List[str]:
        body = text[len("kickoff:"):].strip() if text.startswith("kickoff:") else text
        goal, _, context = body.partition(" | context: ")
        self._goal_shown = True
        out = [self._line(ts, "TASK  ", goal.strip(), "goal", BOLD)]
        if context.strip():
            out.append(self._line("", "context: ", context.strip(), "context", DIM))
        return out + [""]

    def _render_result(self, ts: str, text: str) -> List[str]:
        match = _RESULT_RE.match(text)
        if match is None:
            return [self._line(ts, "  ", text, "other", DIM, fit=True)]
        failed = match.group("status") == "ERROR"
        dur = match.group("dur") or ""
        preview = _payload_preview(match.group("body"), self.ascii)
        if failed:
            # An error is the one result worth reading in full: it wraps. When
            # the payload names its error, that message is the line; the JSON
            # around it is in the transcript file.
            preview = labels.error_text(match.group("body"))
            mark = "x " if self.ascii else "\u2717 "
            head = "%sERROR %s  " % (mark, dur)
            return [self._line(ts, head, preview, "error", Style.fg(203),
                               marker_codes=[BOLD, Style.fg(203)])]
        head = "  ok %s  " % dur if dur else "  ok  "
        return [self._line(ts, head, preview, "other", DIM, fit=True)]

    def _render_final(self, ts: str, text: str) -> List[str]:
        s = self.style
        fields = dict(_FINAL_KV.findall(text.split("summary:", 1)[0]))
        status = fields.get("status", "")
        if text.startswith("end "):
            reason = fields.get("exit_reason", "")
            err_match = re.search(r"(?:^|\s)error:\s*(.+)$", text)
            err_msg = err_match.group(1).strip() if err_match else ""
            out: List[str] = []
            # The closing line repeats the status; only an exit reason that
            # differs from it (interrupted, max_iterations) is news.
            if reason and reason != status:
                out.append(s(ts + "  ", DIM) + s("exit: %s" % reason, BOLD, Style.fg(214)))
            if err_msg:
                out.append(s(ts + "  ", DIM) + s("error: %s" % err_msg, BOLD, Style.fg(203)))
            return out
        self._final_status = status
        ok = status in ("completed", "done", "success")
        kind = "done" if ok else "fail"
        dur = fields.get("duration", "")
        try:
            dur = labels.duration(float(dur.rstrip("s"))) if dur else ""
        except ValueError:
            pass
        head = "%s %s" % (labels.glyph(kind, self.ascii), status or "finished")
        if dur:
            head += " in %s" % dur
        out = ["", s(ts + "  ", DIM) + s(head, BOLD, Style.fg(114 if ok else 203))]
        if "summary:" in text:
            summary_text = text.split("summary:", 1)[1].strip()
            if summary_text and (not self._saw_assistant or summary_text != self._last_assistant):
                out.append(self._line("", "summary: ", summary_text, "assistant", marker_codes=[DIM]))
        return out


# --------------------------------------------------------------------------- follow

def _pane_width(default: int = 100) -> int:
    try:
        return max(20, os.get_terminal_size(sys.stdout.fileno()).columns)
    except (OSError, ValueError, AttributeError):
        return default


def quiet_tty():
    """Stop the terminal echoing typed keys; returns a function that undoes it.

    A worker pane is a view, not a prompt. The same command can be run by hand
    in a reader's own shell, so the caller must restore the terminal on the way
    out: a shell left without echo looks broken.
    """
    try:
        import termios
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except Exception:
        return lambda: None

    def restore() -> None:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        except Exception:
            pass

    return restore


def interactive_tty(*, mouse: bool = False):
    """Put stdin into cbreak no-echo mode (preserving ISIG/OPOST) for live TUI keys.

    When ``mouse=True``, enables SGR 1006 left-click/wheel reporting on stdout.
    Never enable ``mouse=True`` in a scrolling log pane (``run_tail``), or tmux
    mouse-wheel scrolling and drag-selection would be intercepted.
    Returns a ``restore()`` callable that puts terminal attributes and mouse
    mode back cleanly.
    """
    try:
        import termios
        fd = sys.stdin.fileno()
        if not os.isatty(fd):
            return lambda: None
        saved = termios.tcgetattr(fd)
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~(termios.ECHO | termios.ICANON)
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except Exception:
        return lambda: None

    mouse_on = False
    if mouse:
        try:
            sys.stdout.write("\033[?1000h\033[?1006h")
            sys.stdout.flush()
            mouse_on = True
        except (OSError, ValueError):
            pass

    def restore() -> None:
        if mouse_on:
            try:
                sys.stdout.write("\033[?1006l\033[?1000l")
                sys.stdout.flush()
            except (OSError, ValueError):
                pass
        try:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        except Exception:
            pass

    return restore


_SGR_MOUSE_RE = re.compile(r"^<(\d+);(\d+);(\d+)([Mm])$")


class InputParser:
    """Incremental parser for single keys, arrow keys, and SGR mouse events.

    Consumes complete CSI, SS3, and string-terminated (OSC/DCS/SOS/PM/APC)
    escape sequences so terminal responses (e.g. ``\\x1b]11;rgb:ffff/...\\x07``)
    and unrelated keys (e.g. ``Ctrl-Right`` ``\\x1b[1;5C``) never misfire
    ``c``/``o``/``f``.
    """

    _STRING_INTRODUCERS = frozenset(("]", "P", "X", "^", "_"))
    _MAX_SEQ = 256

    def __init__(self) -> None:
        import codecs
        self._decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        self._buf = ""
        self._esc_at = 0.0

    def feed(self, data: bytes) -> List[Tuple]:
        now = time.monotonic()
        if self._buf == "\x1b" and (now - self._esc_at) > 0.05:
            self._buf = ""
        if not data:
            return []
        self._buf += self._decoder.decode(data, final=False)
        events: List[Tuple] = []
        buf = self._buf
        i = 0
        n = len(buf)
        while i < n:
            ch = buf[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self._esc_at = now
                    break  # wait for next byte
                nxt = buf[i + 1]
                if nxt == "[":
                    # CSI sequence: \x1b[ <params> <final 0x40..0x7E>
                    j = i + 2
                    while j < n and not ("@" <= buf[j] <= "~"):
                        j += 1
                    if j >= n:
                        if n - i > 32:
                            i += 2  # drop malformed runaway sequence
                            continue
                        break  # incomplete CSI
                    body = buf[i + 2:j]
                    final = buf[j]
                    i = j + 1
                    if not body and final == "A":
                        events.append(("key", "up"))
                    elif not body and final == "B":
                        events.append(("key", "down"))
                    elif final in ("M", "m") and body.startswith("<"):
                        m = _SGR_MOUSE_RE.match(body + final)
                        if m:
                            btn, col, row, kind = (
                                int(m.group(1)),
                                int(m.group(2)),
                                int(m.group(3)),
                                m.group(4),
                            )
                            if kind == "M":
                                if btn == 0:
                                    events.append(("click", col, row))
                                elif btn == 64:
                                    events.append(("wheel", "up"))
                                elif btn == 65:
                                    events.append(("wheel", "down"))
                    continue
                if nxt == "O":
                    if i + 2 >= n:
                        break
                    final = buf[i + 2]
                    i += 3
                    if final == "A":
                        events.append(("key", "up"))
                    elif final == "B":
                        events.append(("key", "down"))
                    continue
                if nxt in self._STRING_INTRODUCERS:
                    # OSC/DCS/SOS/PM/APC: terminated by BEL (\x07) or ST (\x1b\\).
                    j = i + 2
                    end_pos = -1
                    while j < n:
                        if buf[j] == "\x07":
                            end_pos = j + 1
                            break
                        if buf[j] == "\x1b":
                            if j + 1 >= n:
                                break  # might be split ST (\x1b\\)
                            if buf[j + 1] == "\\":
                                end_pos = j + 2
                                break
                        j += 1
                    if end_pos != -1:
                        i = end_pos
                        continue
                    if n - i > self._MAX_SEQ:
                        i = n  # drop runaway unterminated string sequence
                        break
                    break  # wait for terminator
                # Bare ESC or Alt+key: skip ESC + following char so Alt-c doesn't misfire.
                i += 2
                continue
            if ch in ("\r", "\n"):
                if ch == "\r" and i + 1 < n and buf[i + 1] == "\n":
                    i += 1
                events.append(("key", "enter"))
                i += 1
                continue
            low = ch.lower()
            if low in ("o", "f", "c", "j", "k"):
                events.append(("key", low))
            i += 1
        self._buf = buf[i:]
        return events


def read_stdin_nonblocking(fd: int) -> Tuple[bytes, bool]:
    """Read all currently available bytes from ``fd`` without blocking.

    Returns ``(data, eof)``.
    """
    import select as _select
    chunks: List[bytes] = []
    eof = False
    while True:
        try:
            r, _, _ = _select.select([fd], [], [], 0)
        except (OSError, ValueError):
            break
        if not r:
            break
        try:
            chunk = os.read(fd, 1024)
        except OSError:
            break
        if not chunk:
            eof = True
            break
        chunks.append(chunk)
        if len(chunk) < 1024:
            break
    return b"".join(chunks), eof


def _emit(lines: List[str]) -> bool:
    if not lines:
        return True
    try:
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
        return True
    except (OSError, ValueError):
        return False              # the pane is gone


def _discover_session_id(path: str) -> Optional[str]:
    """Read ``session: <sid>`` from the transcript header or sibling ``manifest.json``."""
    p = Path(path)
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as handle:
            for _ in range(20):
                line = handle.readline()
                if not line:
                    break
                if _EVENT_RE.match(line.rstrip("\r\n")):
                    break
                stripped = line.strip()
                if stripped.startswith("session:"):
                    sid = stripped.split(":", 1)[1].strip()
                    if sid:
                        return sid
    except OSError:
        pass
    manifest_path = p.parent / "manifest.json"
    if manifest_path.is_file():
        try:
            import json
            data = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
            tasks = data.get("tasks") if isinstance(data, dict) else None
            if isinstance(tasks, list):
                idx_match = re.match(r"^task-(\d+)\.log$", p.name)
                target_idx = int(idx_match.group(1)) if idx_match else None
                for pos, task in enumerate(tasks):
                    if not isinstance(task, dict):
                        continue
                    t_log = task.get("log")
                    t_idx = task.get("index", pos)
                    if (isinstance(t_log, str) and Path(t_log).name == p.name) or (
                        target_idx is not None and t_idx == target_idx
                    ):
                        sid = task.get("session_id")
                        if isinstance(sid, str) and sid.strip():
                            return sid.strip()
        except (OSError, ValueError, TypeError):
            pass
    return None


def _notify_pane(pane_id: str, message: str) -> None:
    """Surface action feedback without polluting a scrolling transcript pane."""
    if pane_id:
        from . import tmuxio
        rc, _ = tmuxio.run("display-message", "-t", pane_id, "hermes-tmux: %s" % message)
        if rc == 0:
            return
    try:
        sys.stderr.write("hermes-tmux: %s\n" % message)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _tail_wait_s(has_pending: bool, pane_id: str, last_pane_check: float,
                 now: Optional[float] = None) -> float:
    """How long ``run_tail`` may block before its next look.

    The 1 s timer exists for exactly one thing: releasing a ``think`` preview
    line whose writer went quiet mid-line. With nothing held there is nothing to
    release, and the loop can block on kqueue file/dir events until the periodic
    pane-existence check is due — which is why an idle pane costs no timer wake
    at all. A held line keeps the prompt 1 s flush.
    """
    if has_pending:
        return _POLL_S
    if not pane_id:
        return _PANE_CHECK_S
    current = time.time() if now is None else float(now)
    until_check = _PANE_CHECK_S - (current - last_pane_check)
    return max(0.05, min(_PANE_CHECK_S, until_check))


def run_tail(path: str, follow: bool = True) -> int:
    """Print the transcript at ``path`` readably and keep following it."""
    import signal
    colour = colour_enabled()
    ascii_mode = labels.ascii_only()
    fmt = Formatter(_pane_width(), colour, ascii_mode)
    style = Style(colour)
    # No cursor and no echo while following: the pane is a view, and a
    # blinking block invites typing. Both are put back on the way out, because
    # this command also runs in a reader's own shell.
    # Use cbreak (never app mouse mode) when stdin is a TTY so single-key
    # transcript controls (o/f/c) work while tmux scrolling & copy-mode stay intact.
    restore = lambda: None
    cursor_hidden = False
    stdin_fd: Optional[int] = None
    if follow:
        try:
            fd = sys.stdin.fileno()
            if os.isatty(fd):
                stdin_fd = fd
        except (OSError, ValueError, AttributeError):
            stdin_fd = None

    from .watch import WatchSet
    watcher = WatchSet()
    try:
        if colour and follow:
            sys.stdout.write("\033[?25l")
            cursor_hidden = True
        if follow:
            restore = interactive_tty(mouse=False) if stdin_fd is not None else quiet_tty()
            def _stop(*_args):
                raise KeyboardInterrupt
            for _sig in (signal.SIGTERM, signal.SIGHUP):
                try:
                    signal.signal(_sig, _stop)
                except (OSError, ValueError):
                    pass
        header_lines = [style("transcript: %s" % labels.defuse(path), DIM)]
        sid = _discover_session_id(path)
        if sid:
            safe_sid = labels.defuse(sid)
            header_lines.append(
                style("session: %s  (full record: hermes sessions export %s)" % (safe_sid, safe_sid), DIM)
            )
        if follow:
            header_lines.append(
                style("controls: [o] Open  [f] Finder  [c] Copy", DIM)
            )
        header_lines.append("")
        if not _emit(header_lines):
            return 0

        pane_id = os.environ.get("TMUX_PANE", "")
        if stdin_fd is not None:
            watcher.watch_stdin(stdin_fd)
        parser = InputParser()
        offset = 0
        pending = b""
        ident = None          # (st_dev, st_ino) of the file being followed
        last_pane_check = time.time()
        while True:
            try:
                stat = os.stat(path)
                size, current = stat.st_size, (stat.st_dev, stat.st_ino)
            except OSError:
                size, current = -1, None
            # Rotation is not only truncation: a replacement file that is
            # larger than the old offset used to be read from the middle, so
            # the pane showed half a line and silently skipped the beginning.
            if ident is not None and current is not None and current != ident:
                # A held ``think`` belongs to the old file: show it rather than
                # dropping it, then start the new file with fresh state.
                _emit(fmt.flush())
                offset, pending = 0, b""
                fmt = Formatter(fmt.width, colour, ascii_mode)
            if current is not None:
                ident = current
            if 0 <= size < offset:
                offset, pending = 0, b""        # truncated: start over
            if size > offset:
                try:
                    with open(path, "rb") as handle:
                        handle.seek(offset)
                        chunk = handle.read()
                except OSError:
                    # The file can be stat'd but not read (permissions, a
                    # directory path, a transient replacement). Do not spin:
                    # wait for the next change and try again.
                    if not follow:
                        _emit(fmt.flush())
                        return 0
                    watcher.sync([Path(path).parent], [Path(path)])
                    watcher.wait(_POLL_S)
                    continue
                offset += len(chunk)
                pending += chunk
                *complete, pending = pending.split(b"\n")
                # One-line entries are fitted to the pane as it is now; text
                # already printed is the terminal's to re-wrap.
                fmt.width = _pane_width(fmt.width)
                out: List[str] = []
                for raw in complete:
                    out.extend(fmt.feed(raw.decode("utf-8", "replace")))
                if not _emit(out):
                    return 0
                continue
            if not follow:
                # A one-shot read shows everything on disk, including a last
                # line the writer has not terminated yet.
                tail = fmt.feed(pending.decode("utf-8", "replace")) if pending.strip() else []
                _emit(tail + fmt.flush())
                return 0
            p_obj = Path(path)
            watcher.sync([p_obj.parent] if p_obj.parent.is_dir() else [], [p_obj])
            # Wake only for a line this pane is holding back. A partial `think`
            # preview must be released promptly, so it keeps the 1 s timer; with
            # nothing buffered the timer has no purpose at all and the wait
            # blocks on kqueue file/dir events until the pane check is due.
            timeout = _tail_wait_s(fmt.has_pending, pane_id, last_pane_check)
            # Nothing new within one wait: a held line was not a preview.
            fired = watcher.wait(timeout)
            if watcher.stdin_ready and stdin_fd is not None:
                raw_in, eof = read_stdin_nonblocking(stdin_fd)
                if eof:
                    watcher.unwatch_stdin()
                    stdin_fd = None
                for ev in parser.feed(raw_in):
                    if ev[0] == "key" and ev[1] in ("o", "f", "c"):
                        action = {"o": "open", "f": "finder", "c": "copy"}[ev[1]]
                        _notify_pane(
                            pane_id,
                            "Copying transcript..." if action == "copy" else "Exporting transcript...",
                        )
                        _ok, msg, _exported = run_transcript_action(action, log_path=path)
                        _notify_pane(pane_id, msg)
            elif not fired and not _emit(fmt.flush()):
                return 0
            now = time.time()
            if pane_id and now - last_pane_check >= _PANE_CHECK_S:
                last_pane_check = now
                from . import tmuxio
                # A server killed outright does not always hang up its panes'
                # processes; without this the follower would outlive its pane.
                if not tmuxio.pane_exists(pane_id):
                    return 0
    except KeyboardInterrupt:
        return 0
    finally:
        watcher.close()
        restore()
        if cursor_hidden:
            try:
                sys.stdout.write("\033[?25h")
                sys.stdout.flush()
            except (OSError, ValueError):
                pass


# --------------------------------------------------------------------------- SessionDB export

def _find_hermes_agent_root() -> Optional[Path]:
    """Locate the hermes-agent checkout so SessionDB/exporter modules can be imported."""
    candidates: List[Path] = []
    env_root = os.environ.get("HERMES_AGENT_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root).expanduser())
    candidates.append(Path.home() / ".hermes" / "hermes-agent")
    which_hermes = shutil.which("hermes")
    if which_hermes:
        resolved = Path(which_hermes).resolve()
        for parent in resolved.parents:
            candidates.append(parent)
    for cand in candidates:
        if (cand / "persistence_assembly.py").is_file() and (
            cand / "hermes_cli" / "session_export_md.py"
        ).is_file():
            return cand
    return None


def _ensure_hermes_agent_importable() -> bool:
    """Ensure ``persistence_assembly``, ``session_export``, and ``session_export_md`` are importable."""
    try:
        import persistence_assembly  # noqa: F401
        import hermes_cli.session_export  # noqa: F401
        import hermes_cli.session_export_md  # noqa: F401
        return True
    except ImportError:
        pass
    root = _find_hermes_agent_root()
    if root is None:
        return False
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.append(root_str)
    try:
        import persistence_assembly  # noqa: F401
        import hermes_cli.session_export  # noqa: F401
        import hermes_cli.session_export_md  # noqa: F401
        return True
    except ImportError:
        return False


@contextlib.contextmanager
def _open_readonly_store(home: Path):
    """Open Hermes SessionDB in read-only mode without creating, migrating, or locking writers."""
    import persistence_assembly as pa

    db_path = home / "state.db"
    try:
        with pa.open_persistence_reader(home) as reader:
            reader.ready()
            yield reader
            return
    except ModuleNotFoundError as exc:
        if "ruamel" not in str(exc) and "yaml" not in str(exc):
            raise

    from persistence.sqlite import SQLiteBackend

    scope = pa.profile_scope(home=home)
    backend = SQLiteBackend({scope.hermes_home_key: db_path}, read_only=True)
    try:
        yield backend.open(scope)
    finally:
        backend.close()


def _find_hermes_launcher(agent_root: Optional[Path]) -> Optional[str]:
    """Locate the installed ``hermes`` launcher script."""
    candidates: List[str] = []
    if agent_root is not None:
        local_launcher = agent_root / ".hermes" / "bin" / "hermes"
        if local_launcher.is_file() and os.access(local_launcher, os.X_OK):
            candidates.append(str(local_launcher))
    which_hermes = shutil.which("hermes")
    if which_hermes and os.path.isfile(which_hermes) and os.access(which_hermes, os.X_OK):
        candidates.append(which_hermes)
    return candidates[0] if candidates else None


def _resolve_hermes_runtime(agent_root: Optional[Path]) -> Optional[Tuple[str, str]]:
    """Resolve the authoritative Hermes runtime ``(mode, python_executable)``.

    Prefers the installed ``hermes --print-runtime-command`` store Python
    (which activates the committed Hermes dependency environment via
    ``hermes_bootstrap``), falling back to a checkout-local virtualenv only
    when no store launcher is available. Never picks an arbitrary bare
    ``python3.x`` from PATH that lacks Hermes dependencies.
    """
    launcher = _find_hermes_launcher(agent_root)
    if launcher is not None:
        probe_env = dict(os.environ)
        probe_env.pop("HERMES_HOME", None)
        probe_env.pop("PYTHONPATH", None)
        probe_env.pop("PYTHONHOME", None)
        probe_env.pop("VIRTUAL_ENV", None)
        probe_env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
        try:
            proc = subprocess.run(
                [launcher, "--print-runtime-command"],
                capture_output=True,
                text=True,
                env=probe_env,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                cmd = json.loads(proc.stdout)
                if (
                    isinstance(cmd, list)
                    and cmd
                    and isinstance(cmd[0], str)
                    and os.path.isfile(cmd[0])
                    and os.access(cmd[0], os.X_OK)
                ):
                    return ("store_bootstrap", cmd[0])
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    if agent_root is not None:
        current = os.path.realpath(sys.executable)
        for rel in (".venv/bin/python", "venv/bin/python"):
            cand = agent_root / rel
            if cand.is_file() and os.access(cand, os.X_OK):
                if os.path.realpath(str(cand)) != current:
                    return ("venv", str(cand))
    return None


def _export_via_hermes_runtime(
    runtime: Tuple[str, str],
    agent_root: Path,
    sid: str,
    target_home: Path,
    active_note: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Delegate in-memory SessionDB markdown export to the resolved Hermes runtime."""
    mode, py_exe = runtime
    repo_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["HERMES_AGENT_ROOT"] = str(agent_root)
    env["_HERMES_TMUX_EXPORT_SUBPROC"] = "1"

    if mode == "store_bootstrap":
        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)
        env.pop("HERMES_HOME", None)
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
        code = (
            "import contextlib, json, os, sys; from pathlib import Path; "
            "os.environ.pop('PYTHONHOME', None); os.environ.pop('PYTHONPATH', None); "
            "os.environ.pop('VIRTUAL_ENV', None); os.environ.pop('HERMES_HOME', None); "
            "repo_root, agent_root, sid, target_home, active_note = sys.argv[1:6]; "
            "sys.path.insert(0, agent_root); "
            "sys._hermes_pin_default_home = True; "
            "ctx = contextlib.redirect_stdout(sys.stderr)\n"
            "with ctx:\n"
            "    import hermes_bootstrap\n"
            "if repo_root not in sys.path:\n"
            "    sys.path.insert(0, repo_root)\n"
            "from hermes_tmux.transcript import export_session_markdown\n"
            "md, err = export_session_markdown(sid, home=Path(target_home), active_note=(active_note or None))\n"
            "sys.stdout.write(json.dumps({'md': md, 'err': err}))\n"
        )
        argv = [py_exe, "-I", "-c", code, repo_root, str(agent_root), sid, str(target_home), active_note or ""]
    else:
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (repo_root, str(agent_root), existing_pp) if p
        )
        code = (
            "import json, sys; from pathlib import Path; "
            "from hermes_tmux.transcript import export_session_markdown; "
            "md, err = export_session_markdown(sys.argv[1], home=Path(sys.argv[2]), "
            "active_note=(sys.argv[3] or None)); "
            "sys.stdout.write(json.dumps({'md': md, 'err': err}))"
        )
        argv = [py_exe, "-c", code, sid, str(target_home), active_note or ""]

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "could not invoke %s for SessionDB export: %s" % (py_exe, exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else ("exit %d" % proc.returncode)
        return None, "SessionDB export failed via %s: %s" % (py_exe, msg)
    try:
        payload = json.loads(proc.stdout)
        return payload.get("md"), payload.get("err")
    except (ValueError, TypeError) as exc:
        return None, "invalid SessionDB export response: %s" % exc


def _try_export_in_process(
    sid: str,
    target_home: Path,
    active_note: Optional[str],
) -> Tuple[Optional[str], Optional[str], bool]:
    """Attempt in-process SessionDB export.

    Returns ``(markdown_text, error_message, needs_delegation)``.
    """
    if not _ensure_hermes_agent_importable():
        return None, None, True

    try:
        from hermes_cli.session_export import to_legacy_export_dict
        from hermes_cli.session_export_md import render_session_markdown

        with _open_readonly_store(target_home) as store:
            record = store.maintenance.export_session_lineage(sid, include_compacted=True)
            if record is None:
                record = store.maintenance.export_session(sid, include_compacted=True)
            if record is None:
                return None, (
                    "session %r not found in SessionDB "
                    "(it may have been pruned or not yet committed)" % sid
                ), False
            data = to_legacy_export_dict(record, session_id=sid)
        rendered = render_session_markdown(data, fmt="md")
    except ModuleNotFoundError as exc:
        return None, "could not read SessionDB for %r: %s" % (sid, exc), True
    except Exception as exc:
        return None, "could not read SessionDB for %r: %s" % (sid, exc), False

    if active_note:
        rendered = active_note.rstrip() + "\n\n" + rendered
    elif data.get("ended_at") in (None, ""):
        note = (
            "> Note: session `%s` is still active or has no ended_at timestamp; "
            "showing committed messages so far." % sid
        )
        rendered = note + "\n\n" + rendered
    return rendered, None, False


def export_session_markdown(
    session_id: str,
    *,
    home: Optional[Path] = None,
    active_note: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Read and render a complete, untruncated SessionDB transcript in-memory.

    Returns ``(markdown_text, error_message)``. Never creates temp/export files
    and never mutates ``state.db``.
    """
    from . import state as state_mod

    sid = (session_id or "").strip()
    if not sid:
        return None, "missing session_id"

    target_home = state_mod.hermes_home(home)
    db_path = target_home / "state.db"
    if not db_path.is_file():
        return None, "SessionDB not found at %s" % db_path

    md, err, needs_delegation = _try_export_in_process(sid, target_home, active_note)
    if not needs_delegation:
        return md, err

    if not os.environ.get("_HERMES_TMUX_EXPORT_SUBPROC"):
        agent_root = _find_hermes_agent_root()
        runtime = _resolve_hermes_runtime(agent_root)
        if agent_root is not None and runtime is not None:
            return _export_via_hermes_runtime(
                runtime, agent_root, sid, target_home, active_note
            )

    return None, (
        err
        or (
            "Hermes SessionDB modules not found "
            "(set HERMES_AGENT_ROOT or install ~/.hermes/hermes-agent)"
        )
    )


def emit_transcript_output(
    text: str,
    *,
    no_pager: bool = False,
    stream=None,
) -> int:
    """Stream transcript text to stdout or pipe to ``${PAGER:-less -R}`` on a TTY.

    Defuses raw terminal escape sequences when outputting to a TTY. Never creates
    temporary or persistent scratch files.
    """
    out_stream = sys.stdout if stream is None else stream
    try:
        is_tty = bool(out_stream.isatty())
    except (AttributeError, ValueError):
        is_tty = False

    payload = (
        "\n".join(labels.defuse(line) for line in text.split("\n"))
        if is_tty
        else text
    )
    if payload and not payload.endswith("\n"):
        payload += "\n"

    if is_tty and not no_pager and stream is None:
        pager_raw = os.environ.get("PAGER", "").strip() or "less -R"
        try:
            argv = shlex.split(pager_raw)
        except ValueError:
            argv = ["less", "-R"]
        if argv and shutil.which(argv[0]):
            try:
                proc = subprocess.Popen(argv, stdin=subprocess.PIPE, text=True)
                try:
                    proc.communicate(input=payload)
                except BrokenPipeError:
                    pass
                rc = proc.returncode
                return 0 if rc in (0, None) else int(rc)
            except OSError:
                pass

    try:
        out_stream.write(payload)
        out_stream.flush()
    except BrokenPipeError:
        return 0
    return 0


# --------------------------------------------------------------------------- transcript actions

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_token(value: str, fallback: str = "unknown") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (value or "").strip()).strip("._-")
    return cleaned or fallback


def _fmt_size(byte_count: int) -> str:
    if byte_count < 1024:
        return "%d B" % byte_count
    if byte_count < 1024 * 1024:
        return "%.1f KB" % (byte_count / 1024.0)
    return "%.1f MB" % (byte_count / (1024.0 * 1024.0))


def _match_worker_by_ref(raw_ref: str, workers: List) -> Optional[object]:
    ref = raw_ref.replace("deleg_", "")
    matches = [
        w for w in workers
        if ref in ("%s#%s" % (w.delegation_id[-8:], w.task_index))
        or ref == w.delegation_id[-8:]
        or raw_ref == w.key
        or raw_ref == w.delegation_id
        or (w.session_id and raw_ref == w.session_id)
    ]
    if len({w.key for w in matches}) > 1 and "#" not in ref:
        matches = [w for w in matches if w.task_index == 0] or matches[:1]
    return matches[0] if matches else None


def _match_worker_by_log(log_path: str, workers: List) -> Optional[object]:
    try:
        target = str(Path(log_path).expanduser().resolve())
    except OSError:
        target = os.path.abspath(log_path)
    for w in workers:
        lp = getattr(w, "log_path", None) or getattr(w, "_log_path", None)
        if not lp:
            continue
        try:
            cand = str(Path(lp).expanduser().resolve())
        except OSError:
            cand = os.path.abspath(lp)
        if cand == target:
            return w
    return None


def resolve_worker_transcript(
    *,
    worker=None,
    ref: Optional[str] = None,
    log_path: Optional[str] = None,
    home: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, str]]]:
    """Resolve a worker/log/session ref and render its authoritative Markdown.

    Reuses ``state.load_workers`` and ``export_session_markdown`` (including
    authoritative Hermes runtime delegation). Never creates files and never
    mutates ``state.db``.
    Returns ``(markdown_text, error_message, metadata_dict)``.
    """
    from . import state as state_mod

    raw_ref = (ref or "").strip()
    target_worker = worker
    if target_worker is None and (raw_ref or log_path):
        all_workers = state_mod.load_workers(home=home, limit=-1)
        if raw_ref:
            target_worker = _match_worker_by_ref(raw_ref, all_workers)
        elif log_path:
            target_worker = _match_worker_by_log(log_path, all_workers)

    active_note: Optional[str] = None
    is_active = False
    if target_worker is not None:
        session_id = (getattr(target_worker, "session_id", None) or "").strip()
        candidate_log = log_path or getattr(target_worker, "log_path", None)
        if not session_id and candidate_log:
            session_id = (_discover_session_id(str(candidate_log)) or "").strip()
        if not session_id:
            msg = "worker %s has no recorded session_id" % getattr(target_worker, "key", "?")
            lp = getattr(target_worker, "log_path", None) or log_path
            if lp:
                msg += " (live log: %s)" % lp
            return None, msg, None
        wstate = (getattr(target_worker, "state", None) or "").lower()
        if wstate in state_mod.NON_TERMINAL_DB_STATES:
            is_active = True
            active_note = (
                "> Note: worker `%s` is still %s; showing committed messages from SessionDB so far."
                % (getattr(target_worker, "key", "?"), getattr(target_worker, "state", "running"))
            )
        meta: Dict[str, str] = {
            "session_id": session_id,
            "worker_key": str(getattr(target_worker, "key", "") or ""),
            "delegation_id": str(getattr(target_worker, "delegation_id", "") or ""),
            "task_index": str(getattr(target_worker, "task_index", 0)),
            "log_path": str(getattr(target_worker, "log_path", None) or log_path or ""),
            "active": "1" if is_active else "0",
        }
    elif log_path:
        session_id = (_discover_session_id(log_path) or "").strip()
        if not session_id:
            return None, "transcript %s has no recorded session_id" % Path(log_path).name, None
        meta = {
            "session_id": session_id,
            "worker_key": "",
            "delegation_id": "",
            "task_index": "",
            "log_path": str(log_path),
            "active": "0",
        }
    elif raw_ref:
        session_id = raw_ref
        meta = {
            "session_id": session_id,
            "worker_key": "",
            "delegation_id": "",
            "task_index": "",
            "log_path": "",
            "active": "0",
        }
    else:
        return None, "no worker selected", None

    md, err = export_session_markdown(session_id, home=home, active_note=active_note)
    if err or md is None:
        if target_worker is not None:
            msg = "%s (worker %s)" % (err or "session not found", getattr(target_worker, "key", "?"))
            lp = getattr(target_worker, "log_path", None) or log_path
            if lp:
                msg += " (live log: %s)" % lp
            return None, msg, None
        if raw_ref:
            return None, (
                "no worker or session matches %r (%s; ids are in `hermes-tmux status`)"
                % (raw_ref, err or "not found")
            ), None
        return None, err or "session not found", None

    return md, None, meta


def _export_filename(meta: Dict[str, str]) -> str:
    deleg = meta.get("delegation_id", "")
    tidx = meta.get("task_index", "")
    sid = meta.get("session_id", "")
    sid_short = _safe_token(sid[-12:] if len(sid) > 12 else sid, "session")
    if deleg:
        deleg_short = _safe_token(deleg.replace("deleg_", "")[-12:], "worker")
        idx_tok = _safe_token(tidx, "0")
        return "worker-%s-task-%s-%s.md" % (deleg_short, idx_tok, sid_short)
    return "session-%s.md" % _safe_token(sid, "transcript")


def exports_dir(home: Optional[Path] = None) -> Path:
    from .watch import state_root
    return state_root(home) / "exports"


def write_transcript_export(
    markdown: str,
    meta: Dict[str, str],
    *,
    home: Optional[Path] = None,
) -> Tuple[Optional[Path], Optional[str]]:
    """Atomically write authoritative Markdown into ``<HERMES_HOME>/cache/hermes-tmux/exports/``."""
    from .watch import atomic_write

    target_dir = exports_dir(home)
    target = target_dir / _export_filename(meta)
    payload = markdown if markdown.endswith("\n") else (markdown + "\n")
    if not atomic_write(target, payload):
        return None, "could not write transcript export to %s" % target
    return target, None


def _run_cmd(argv: List[str], *, input_text: Optional[str] = None, runner=None):
    fn = subprocess.run if runner is None else runner
    kwargs = {"capture_output": True, "text": True, "timeout": 10}
    if input_text is not None:
        kwargs["input"] = input_text
    return fn(argv, **kwargs)


def run_transcript_action(
    action: str,
    *,
    worker=None,
    ref: Optional[str] = None,
    log_path: Optional[str] = None,
    home: Optional[Path] = None,
    runner=None,
) -> Tuple[bool, str, Optional[Path]]:
    """Execute one transcript control action: ``open``, ``finder``, or ``copy``.

    * ``open``: export authoritative Markdown and open in CotEditor, falling back
      to the default editor via ``open <path>`` (then ``open -t <path>``).
    * ``finder``: export authoritative Markdown and reveal via ``open -R <path>``.
    * ``copy``: copy full authoritative Markdown to clipboard via ``pbcopy`` with
      zero file or export-directory creation.

    Returns ``(ok, human_message, exported_path_or_none)``.
    """
    act = (action or "").strip().lower()
    if act not in ("open", "finder", "copy"):
        return False, "unknown transcript action: %r" % action, None

    md, err, meta = resolve_worker_transcript(
        worker=worker, ref=ref, log_path=log_path, home=home
    )
    if err or md is None or meta is None:
        return False, "Transcript unavailable: %s" % (err or "not found"), None

    if act == "copy":
        copy_cmd = None
        for argv in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-ib"]):
            if shutil.which(argv[0]):
                copy_cmd = argv
                break
        if copy_cmd is None:
            return False, "Copy unavailable: no clipboard utility (pbcopy/wl-copy/xclip/xsel)", None
        try:
            proc = _run_cmd(copy_cmd, input_text=md, runner=runner)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "Copy failed: %s" % exc, None
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or ("exit %d" % proc.returncode)
            return False, "Copy failed: %s" % detail, None
        return True, "Copied transcript (%s)" % _fmt_size(len(md.encode("utf-8"))), None

    exported, write_err = write_transcript_export(md, meta, home=home)
    if write_err or exported is None:
        return False, write_err or "Export failed", None

    if act == "finder":
        if sys.platform != "darwin":
            if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
                try:
                    proc = _run_cmd(["xdg-open", str(exported.parent)], runner=runner)
                    if proc.returncode == 0:
                        return True, "Opened directory: %s" % exported.parent, exported
                except (OSError, subprocess.SubprocessError):
                    pass
            return False, "Finder reveal unavailable on %s (exported: %s)" % (sys.platform, exported), exported
        try:
            proc = _run_cmd(["open", "-R", str(exported)], runner=runner)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "Finder reveal failed: %s" % exc, exported
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or ("exit %d" % proc.returncode)
            return False, "Finder reveal failed: %s" % detail, exported
        return True, "Revealed in Finder: %s" % exported.name, exported

    # act == "open": CotEditor/open on macOS, xdg-open on GUI POSIX.
    if sys.platform == "darwin":
        try:
            proc = _run_cmd(["open", "-a", "CotEditor", str(exported)], runner=runner)
            if proc.returncode == 0:
                return True, "Opened in CotEditor: %s" % exported.name, exported
        except (OSError, subprocess.SubprocessError):
            pass
        candidates = (["open", str(exported)], ["open", "-t", str(exported)])
    elif (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
        candidates = (["xdg-open", str(exported)],)
    else:
        return False, "Open unavailable in headless session (exported: %s)" % exported, exported

    last_detail = ""
    for fallback_argv in candidates:
        try:
            proc = _run_cmd(fallback_argv, runner=runner)
            if proc.returncode == 0:
                return True, "Opened in default editor: %s" % exported.name, exported
            last_detail = (proc.stderr or proc.stdout or "").strip() or ("exit %d" % proc.returncode)
        except (OSError, subprocess.SubprocessError) as exc:
            last_detail = str(exc)

    return False, "Open failed: %s" % (last_detail or "no editor available"), exported
