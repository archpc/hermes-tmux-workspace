"""TUI runtime primitives: frame diffing, adaptive polling, background tasks, terminal session."""

from __future__ import annotations

from dataclasses import dataclass
import os
import queue
import select
import shutil
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple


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
        self._invalidated: bool = False

    def needs_render(self, frame: str, width: int, height: int) -> bool:
        return self._last_frame != frame or self._last_size != (width, height)

    def invalidate(self) -> None:
        self._last_frame = None
        self._last_size = None
        self._invalidated = True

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
        size_changed = self._last_size is not None and self._last_size != (width, height)
        do_clear = bool(clear_screen or self._invalidated or size_changed)
        if height > 0:
            lines = frame.split("\n")[:height]
            body = "\n".join(ln + "\033[K" for ln in lines)
        else:
            body = frame
        if do_clear:
            payload = "\033[H\033[2J" + body
        else:
            payload = "\033[H" + body + "\033[J"
        out.write(payload)
        out.flush()
        self._last_frame = frame
        self._last_size = (width, height)
        self._invalidated = False
        return True


@dataclass(frozen=True)
class TaskResult:
    """Result of a background task executed by ``BackgroundTaskRunner``."""

    slot: str
    kind: str
    ok: bool
    value: Any
    error: str
    generation: int
    elapsed_ms: float


class BackgroundTaskRunner:
    """Bounded, generation-tracked background task runner for non-blocking TUI loops."""

    def __init__(
        self,
        *,
        max_workers: int = 2,
        on_complete: Optional[Callable[[], None]] = None,
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        self._on_complete = on_complete
        self._lock = threading.Lock()
        self._results: queue.Queue[TaskResult] = queue.Queue()
        self._in_flight: Dict[str, Tuple[int, str]] = {}
        self._latest_gen: Dict[str, int] = {}
        self._threads: Dict[Tuple[str, int], threading.Thread] = {}
        self._closed = False

    def submit(
        self,
        slot: str,
        fn: Callable[[], Any],
        *,
        kind: str = "read",
        dedupe: bool = True,
        replace: bool = False,
    ) -> Optional[int]:
        """Submit ``fn`` for ``slot``; returns generation int or None if rejected."""
        if kind not in ("read", "mutation"):
            raise ValueError(f"invalid task kind: {kind!r}")

        with self._lock:
            if self._closed:
                return None
            if kind == "mutation" and any(k == "mutation" for _, k in self._in_flight.values()):
                return None
            if slot in self._in_flight and dedupe and not replace:
                return None
            if (
                len(self._in_flight) >= self._max_workers
                and slot not in self._in_flight
                and kind != "mutation"
            ):
                return None

            gen = self._latest_gen.get(slot, 0) + 1
            self._latest_gen[slot] = gen
            self._in_flight[slot] = (gen, kind)
            thread = threading.Thread(
                target=self._run_task,
                args=(slot, gen, kind, fn),
                daemon=True,
                name=f"tui-task-{slot}-{gen}",
            )
            self._threads[(slot, gen)] = thread

        thread.start()
        return gen

    def _run_task(self, slot: str, gen: int, kind: str, fn: Callable[[], Any]) -> None:
        t0 = time.monotonic()
        ok = True
        value: Any = None
        error = ""
        try:
            value = fn()
        except Exception as exc:
            ok = False
            error = str(exc)
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        with self._lock:
            if self._in_flight.get(slot) == (gen, kind):
                del self._in_flight[slot]
            self._threads.pop((slot, gen), None)
            closed = self._closed

        self._results.put(
            TaskResult(
                slot=slot,
                kind=kind,
                ok=ok,
                value=value,
                error=error,
                generation=gen,
                elapsed_ms=elapsed_ms,
            )
        )
        if not closed and self._on_complete is not None:
            try:
                self._on_complete()
            except OSError:
                pass

    def drain(self) -> List[TaskResult]:
        """Drain completed results, dropping stale or cancelled generations."""
        raw: List[TaskResult] = []
        while True:
            try:
                raw.append(self._results.get_nowait())
            except queue.Empty:
                break
        if not raw:
            return []
        with self._lock:
            return [r for r in raw if r.generation >= self._latest_gen.get(r.slot, 0)]

    def cancel_slot(self, slot: str) -> None:
        """Increment generation for ``slot`` so any in-flight result is discarded."""
        with self._lock:
            self._latest_gen[slot] = self._latest_gen.get(slot, 0) + 1

    def in_flight(self, slot: Optional[str] = None) -> bool:
        """Return True if ``slot`` (or any slot when None) has an active task."""
        with self._lock:
            if slot is None:
                return bool(self._in_flight)
            return slot in self._in_flight

    def mutation_in_flight(self) -> bool:
        """Return True if any ``mutation`` task is currently in-flight."""
        with self._lock:
            return any(kind == "mutation" for _, kind in self._in_flight.values())

    def shutdown(self, timeout_s: float = 0.05) -> None:
        """Close runner, cancel all slots, and briefly join non-hung threads."""
        with self._lock:
            self._closed = True
            for slot in list(self._latest_gen.keys()):
                self._latest_gen[slot] += 1
            threads = list(self._threads.values())

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0.0:
                break
            thread.join(timeout=remaining)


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
                setattr(self, fd_attr, None)
                try:
                    os.close(fd)
                except OSError:
                    pass

    def notify(self) -> None:
        """Write 1 non-blocking byte to the wakeup pipe to wake ``wait_input()``."""
        fd = self._sigwinch_write_fd
        if fd is None:
            return
        try:
            os.write(fd, b"n")
        except OSError:
            pass

    def _drain_pipe(self) -> Tuple[bool, bool]:
        """Drain wakeup pipe; returns ``(resized, woken)``."""
        fd = self._sigwinch_read_fd
        if fd is None:
            return False, False
        buf = bytearray()
        while True:
            try:
                chunk = os.read(fd, 64)
                if not chunk:
                    break
                buf.extend(chunk)
            except BlockingIOError:
                break
            except OSError:
                break
        if not buf:
            return False, False
        return (b"w" in buf), True

    def drain_wakeup(self) -> bool:
        """Drain pending wakeup bytes; returns True if a SIGWINCH resize arrived."""
        resized, _woken = self._drain_pipe()
        return resized

    def wait_event(self, timeout_s: float) -> Tuple[bytes, bool, bool, bool]:
        """Wait up to ``timeout_s`` for stdin bytes, SIGWINCH, or ``notify()``.

        Returns ``(stdin_bytes, resized, eof, woken)``.
        """
        fds = []
        if self._stdin_fd is not None:
            fds.append(self._stdin_fd)
        if self._sigwinch_read_fd is not None:
            fds.append(self._sigwinch_read_fd)
        if not fds:
            time.sleep(max(0.0, float(timeout_s)))
            return b"", False, False, False
        try:
            ready, _, _ = select.select(fds, [], [], max(0.0, float(timeout_s)))
        except (InterruptedError, OSError, ValueError):
            resized, woken = self._drain_pipe()
            return b"", resized, False, woken

        if self._sigwinch_read_fd in ready:
            resized, woken = self._drain_pipe()
        else:
            resized, woken = False, False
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
                    self._stdin_fd = None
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
        return data, resized, eof, woken

    def wait_input(self, timeout_s: float) -> Tuple[bytes, bool, bool]:
        """Wait up to ``timeout_s`` for stdin bytes, SIGWINCH, or ``notify()``.

        Returns ``(stdin_bytes, resized, eof)``.
        """
        data, resized, eof, _woken = self.wait_event(timeout_s)
        return data, resized, eof

    def terminal_size(self, default: Tuple[int, int] = (80, 24)) -> Tuple[int, int]:
        try:
            sz = shutil.get_terminal_size(fallback=default)
            return max(1, sz.columns), max(1, sz.lines)
        except Exception:
            return default
