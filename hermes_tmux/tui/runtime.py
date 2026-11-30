"""TUI runtime primitives: frame diffing, adaptive polling, tmux visibility, terminal session."""

from __future__ import annotations

import os
import select
import shutil
import signal
import sys
import time
from typing import Any, Callable, Mapping, Optional, Tuple


def is_tmux_pane_visible(
    pane_id: Optional[str] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
    runner: Optional[Callable[..., Tuple[int, str]]] = None,
) -> bool:
    """Return True if the current (or given) tmux pane is in an active, attached window.

    Defaults to True when not running inside tmux or on any tmux query error.
    Lazily imports ``hermes_tmux.tmuxio`` only when tmux env vars are present
    (and ``runner`` is not supplied).
    """
    env = os.environ if environ is None else environ
    if not env.get("TMUX"):
        return True
    target = pane_id if pane_id is not None else env.get("TMUX_PANE", "")
    if not target:
        return True

    if runner is None:
        try:
            from .. import tmuxio
        except Exception:
            return True
        run_fn = tmuxio.run
    else:
        run_fn = runner

    try:
        rc, out = run_fn(
            "display-message",
            "-p",
            "-t",
            target,
            "#{window_active} #{session_attached}",
        )
    except Exception:
        return True

    if rc != 0 or not out:
        return True
    parts = out.strip().split()
    if len(parts) < 2:
        return True
    try:
        window_active = parts[0] == "1"
        session_attached = int(parts[1]) >= 1
        return window_active and session_attached
    except (ValueError, TypeError):
        return True


class AdaptivePoller:
    """Adaptive poll interval scheduler for TUI loops."""

    def __init__(
        self,
        *,
        pending_s: float = 0.5,
        visible_active_s: float = 2.0,
        visible_idle_s: float = 5.0,
        idle_after_s: float = 15.0,
        hidden_s: float = 10.0,
        now: Optional[float] = None,
    ) -> None:
        self.pending_s = float(pending_s)
        self.visible_active_s = float(visible_active_s)
        self.visible_idle_s = float(visible_idle_s)
        self.idle_after_s = float(idle_after_s)
        self.hidden_s = float(hidden_s)
        self._last_activity = time.monotonic() if now is None else float(now)
        self._pending = False

    def mark_pending(self, *, now: Optional[float] = None) -> None:
        self._pending = True
        self._last_activity = time.monotonic() if now is None else float(now)

    def clear_pending(self) -> None:
        self._pending = False

    def mark_activity(self, *, now: Optional[float] = None) -> None:
        self._last_activity = time.monotonic() if now is None else float(now)

    def interval(self, *, visible: bool = True, now: Optional[float] = None) -> float:
        if not visible:
            return self.hidden_s
        if self._pending:
            return self.pending_s
        t = time.monotonic() if now is None else float(now)
        if (t - self._last_activity) >= self.idle_after_s:
            return self.visible_idle_s
        return self.visible_active_s


class FrameDiffer:
    """Tracks the last rendered frame and dimensions to skip redundant stdout writes."""

    def __init__(self) -> None:
        self._last_frame: Optional[str] = None
        self._last_size: Optional[Tuple[int, int]] = None

    def needs_render(self, frame: str, width: int, height: int) -> bool:
        return self._last_frame != frame or self._last_size != (width, height)

    def invalidate(self) -> None:
        self._last_frame = None
        self._last_size = None

    def render(
        self,
        frame: str,
        width: int,
        height: int,
        *,
        stream: Any = None,
        clear_screen: bool = True,
    ) -> bool:
        """Write ``frame`` to ``stream`` only if content or dimensions changed.

        Returns True if a write occurred, False if skipped as unchanged.
        """
        if not self.needs_render(frame, width, height):
            return False
        out = sys.stdout if stream is None else stream
        payload = ("\033[H\033[2J" + frame) if clear_screen else ("\033[H" + frame + "\033[J")
        out.write(payload)
        out.flush()
        self._last_frame = frame
        self._last_size = (width, height)
        return True


class TerminalSession:
    """Context manager for raw/cbreak interactive TUI mode with SIGWINCH wakeup pipe."""

    def __init__(
        self,
        *,
        mouse: bool = False,
        hide_cursor: bool = True,
        alt_screen: bool = False,
        stdin: Any = None,
        stdout: Any = None,
    ) -> None:
        self.mouse = bool(mouse)
        self.hide_cursor = bool(hide_cursor)
        self.alt_screen = bool(alt_screen)
        self._stdin = sys.stdin if stdin is None else stdin
        self._stdout = sys.stdout if stdout is None else stdout
        self._stdin_fd: Optional[int] = None
        self._saved_termios: Any = None
        self._sigwinch_read_fd: Optional[int] = None
        self._sigwinch_write_fd: Optional[int] = None
        self._prev_sigwinch: Any = None
        self._entered = False
        self._mouse_enabled = False
        self._cursor_hidden = False
        self._alt_enabled = False

    @property
    def stdin_fd(self) -> Optional[int]:
        return self._stdin_fd

    @property
    def wakeup_fd(self) -> Optional[int]:
        return self._sigwinch_read_fd

    def __enter__(self) -> "TerminalSession":
        self._entered = True
        try:
            fd = self._stdin.fileno()
            if os.isatty(fd):
                self._stdin_fd = fd
                import termios

                self._saved_termios = termios.tcgetattr(fd)
                attrs = termios.tcgetattr(fd)
                attrs[3] &= ~(termios.ECHO | termios.ICANON)
                attrs[6][termios.VMIN] = 1
                attrs[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            self._saved_termios = None

        self._setup_sigwinch_pipe()

        seq = ""
        if self.alt_screen:
            seq += "\033[?1049h"
            self._alt_enabled = True
        if self.hide_cursor:
            seq += "\033[?25l"
            self._cursor_hidden = True
        if self.mouse:
            seq += "\033[?1000h\033[?1006h"
            self._mouse_enabled = True
        if seq:
            self._write_stdout(seq)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.restore()

    def restore(self) -> None:
        if not self._entered:
            return
        self._entered = False
        seq = ""
        if self._mouse_enabled:
            seq += "\033[?1006l\033[?1000l"
            self._mouse_enabled = False
        if self._cursor_hidden:
            seq += "\033[?25h"
            self._cursor_hidden = False
        if self._alt_enabled:
            seq += "\033[?1049l"
            self._alt_enabled = False
        if seq:
            self._write_stdout(seq)

        if self._saved_termios is not None and self._stdin_fd is not None:
            try:
                import termios

                termios.tcsetattr(self._stdin_fd, termios.TCSANOW, self._saved_termios)
            except Exception:
                pass
            self._saved_termios = None

        self._teardown_sigwinch_pipe()

    def _write_stdout(self, data: str) -> None:
        try:
            self._stdout.write(data)
            self._stdout.flush()
        except Exception:
            pass

    def _setup_sigwinch_pipe(self) -> None:
        if not hasattr(signal, "SIGWINCH"):
            return
        try:
            r_fd, w_fd = os.pipe()
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
            self._sigwinch_read_fd = r_fd
            self._sigwinch_write_fd = w_fd

            def _on_winch(_signum: int, _frame: Any) -> None:
                try:
                    os.write(w_fd, b"w")
                except OSError:
                    pass

            self._prev_sigwinch = signal.getsignal(signal.SIGWINCH)
            signal.signal(signal.SIGWINCH, _on_winch)
        except Exception:
            self._teardown_sigwinch_pipe()

    def _teardown_sigwinch_pipe(self) -> None:
        if hasattr(signal, "SIGWINCH") and self._prev_sigwinch is not None:
            try:
                signal.signal(signal.SIGWINCH, self._prev_sigwinch)
            except Exception:
                pass
            self._prev_sigwinch = None
        for fd_attr in ("_sigwinch_read_fd", "_sigwinch_write_fd"):
            fd = getattr(self, fd_attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, fd_attr, None)

    def drain_wakeup(self) -> bool:
        """Drain pending SIGWINCH bytes; returns True if a resize signal arrived."""
        fd = self._sigwinch_read_fd
        if fd is None:
            return False
        saw = False
        while True:
            try:
                chunk = os.read(fd, 64)
                if not chunk:
                    break
                saw = True
            except BlockingIOError:
                break
            except OSError:
                break
        return saw

    def wait_input(self, timeout_s: float) -> Tuple[bytes, bool, bool]:
        """Wait up to ``timeout_s`` for stdin bytes or SIGWINCH.

        Returns ``(stdin_bytes, resized, eof)``.
        """
        fds = []
        if self._stdin_fd is not None:
            fds.append(self._stdin_fd)
        if self._sigwinch_read_fd is not None:
            fds.append(self._sigwinch_read_fd)
        if not fds:
            time.sleep(max(0.0, float(timeout_s)))
            return b"", False, False
        try:
            ready, _, _ = select.select(fds, [], [], max(0.0, float(timeout_s)))
        except (InterruptedError, OSError, ValueError):
            return b"", self.drain_wakeup(), False

        resized = self.drain_wakeup() if (self._sigwinch_read_fd in ready) else False
        data = b""
        eof = False
        if self._stdin_fd is not None and self._stdin_fd in ready:
            chunks = []
            while True:
                try:
                    chunk = os.read(self._stdin_fd, 1024)
                except BlockingIOError:
                    break
                except OSError:
                    break
                if not chunk:
                    eof = True
                    break
                chunks.append(chunk)
                if len(chunk) < 1024:
                    break
                # Only continue reading if more bytes are immediately ready so an
                # exact 1024-byte paste cannot block on a cbreak stdin fd.
                try:
                    more, _, _ = select.select([self._stdin_fd], [], [], 0.0)
                except (InterruptedError, OSError, ValueError):
                    break
                if not more:
                    break
            data = b"".join(chunks)
        return data, resized, eof

    def terminal_size(self, default: Tuple[int, int] = (80, 24)) -> Tuple[int, int]:
        try:
            sz = shutil.get_terminal_size(fallback=default)
            return max(1, sz.columns), max(1, sz.lines)
        except Exception:
            return default
