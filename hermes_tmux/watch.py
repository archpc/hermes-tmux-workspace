"""Event-driven coordinator and overview display for the tmux workspace.

Two long-lived processes, both children of the tmux server (so they survive
detach/reattach):

``watch``
    One per workspace (keyed by ``@hx_key`` on the overview window). Holds a
    kqueue over ``state.db``/``state.db-wal``, ``reviews.json``, ``live/``
    directories, manifests, and active transcripts; reconciles worker tabs,
    badges the overview tab, and publishes ``render.txt``. Bursts are coalesced
    and throttled to ``_MIN_RENDER_INTERVAL_S`` (1 Hz), while unchanged
    manifests and historical transcripts are stat-cached in memory.

``follow``
    One per ``agents`` overview pane. Redraws immediately on ``SIGWINCH`` or
    when ``render.txt`` / ``layout.json`` / active delegation files change.
    While the coordinator holds ``watch.lock``, ``follow`` relies on the
    coordinator to observe ``state.db-wal`` so unrelated parent chat writes do
    not wake the pane; if the coordinator is absent, ``follow`` watches
    ``state.db`` directly and degrades gracefully on bounded timer wakes
    (``_FOLLOW_RUNNING_WAKE_S`` while work is running, ``_FOLLOW_WAKE_S`` idle).
"""

from __future__ import annotations

import errno
import fcntl
from contextlib import contextmanager
import json
import os
import select
import shlex
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import tmuxio, tui
from .gate import enabled

STATE_DIR_NAME = "hermes-tmux"
#: Worker tabs open at once. One worker per tab keeps every transcript at the
#: full window size and makes a tab's state exactly one worker's state. Eight
#: labelled tabs still fit a 188-column status line beside the user's windows.
MAX_TABS = 8
#: How long a finished worker keeps its tab after it settles or was last
#: looked at. Long enough to read the result Hermes just reported, short enough
#: that the tab bar shows current work instead of history.
LINGER_S = 300.0


def linger_s() -> float:
    """``LINGER_S``, or ``HERMES_TMUX_LINGER_S`` when set to a number."""
    try:
        return max(0.0, float(os.environ["HERMES_TMUX_LINGER_S"]))
    except (KeyError, ValueError):
        return LINGER_S


OVERVIEW_WINDOW = "agents"
#: Idle wake while a tab is waiting to retire or be acknowledged; otherwise the
#: coordinator sleeps for the whole session-check interval.
_TICK_S = 5.0
_DEBOUNCE_S = 0.12
#: Floor between event-driven passes. state.db-wal is written on every Hermes
#: event, so an unthrottled vnode loop would re-read 40 transcripts many times a
#: second. One second still reads as live and keeps the coordinator cheap.
_MIN_RENDER_INTERVAL_S = 1.0
_TIMER_WAKE_S = 60.0
#: Upper bound on how long the pane may go without re-reading state. Only used so
#: the pane degrades (stale but truthful) instead of freezing when nothing fires.
_FOLLOW_WAKE_S = 60.0
_FOLLOW_RUNNING_WAKE_S = 2.0
#: How often the coordinator checks that its server still exists. `run-shell -b`
#: children are detached from the server's lifetime, so without this the watcher
#: would outlive the session it serves and accumulate one process per session.
_SESSION_CHECK_S = 20.0
_MAX_WATCH_DIRS = 64
_MAX_WATCH_FILES = 256

_VNODE_FLAGS = (
    select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND
    | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
)


# --------------------------------------------------------------------------- paths

def state_root(home: Optional[Path] = None) -> Path:
    from .state import hermes_home
    base = hermes_home(home)
    return base / "cache" / STATE_DIR_NAME


def session_dir(key: str, home: Optional[Path] = None) -> Path:
    return state_root(home) / "sessions" / key


def layout_path(key: str, home: Optional[Path] = None) -> Path:
    return session_dir(key, home) / "layout.json"


def render_path(key: str, home: Optional[Path] = None) -> Path:
    return session_dir(key, home) / "render.txt"


def pid_path(key: str, home: Optional[Path] = None) -> Path:
    return session_dir(key, home) / "watch.pid"


def lock_path(key: str, home: Optional[Path] = None) -> Path:
    return session_dir(key, home) / "watch.lock"


def freebsd_lock_holder(path: Path) -> Optional[int]:
    """F_GETLK identifies a FreeBSD POSIX lock, not a process merely opening it."""
    import ctypes

    class Flock(ctypes.Structure):
        # FreeBSD <sys/fcntl.h>: off_t, off_t, pid_t, short, short, int.
        _fields_ = [("start", ctypes.c_int64), ("length", ctypes.c_int64),
                    ("pid", ctypes.c_int32), ("kind", ctypes.c_short),
                    ("whence", ctypes.c_short), ("sysid", ctypes.c_int)]

    try:
        with path.open("rb") as handle:
            query = Flock(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET, 0)
            answer = Flock.from_buffer_copy(fcntl.fcntl(handle, fcntl.F_GETLK, bytes(query)))
    except (OSError, ValueError):
        return None
    if answer.kind != fcntl.F_WRLCK or answer.pid <= 1 or answer.sysid:
        return None
    return answer.pid


def _watch_lock_op(fd: int, operation: int) -> None:
    # On FreeBSD the two lock types conflict on this inode, so a pre-upgrade
    # flock watcher still excludes new watchers, but is not safe to signal.
    if sys.platform.startswith("freebsd"):
        fcntl.lockf(fd, operation)
    else:
        fcntl.flock(fd, operation)


def coordinator_alive(key: str, home: Optional[Path] = None) -> bool:
    """True when a coordinator currently holds the advisory flock on ``watch.lock``."""
    lp = lock_path(key, home)
    if not lp.is_file():
        return False
    fd = -1
    try:
        fd = os.open(str(lp), os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError) as exc:
        return exc.errno in (errno.EACCES, errno.EAGAIN)
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except (OSError, IOError):
            pass
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def atomic_write(path: Path, text: str) -> bool:
    tmp: Optional[Path] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def read_layout(key: str, home: Optional[Path] = None) -> Dict:
    try:
        return json.loads(layout_path(key, home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@contextmanager
def _layout_lock(key: str, home: Optional[Path] = None):
    """Serialise layout read-modify-write across processes.

    The coordinator, `up`, and every aux command all rewrite layout.json, and
    each one used to write back what it read at the start of its work. A writer
    that was mid-flight while another process published a change silently
    reverted it: `up` then `logs` dropped tail_panes, and the coordinator could
    drop an aux entry. The lock makes the update a transaction.
    """
    path = session_dir(key, home) / ".layout.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+")
    except OSError:
        yield
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def update_layout(key: str, mutate, home: Optional[Path] = None) -> Dict:
    """Read, apply ``mutate``, write, all under the layout lock."""
    with _layout_lock(key, home):
        layout = read_layout(key, home)
        result = mutate(layout)
        if not isinstance(result, dict):
            result = layout
        write_layout(key, result, home)
        return result


def write_layout(key: str, layout: Dict, home: Optional[Path] = None) -> bool:
    layout["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return atomic_write(layout_path(key, home),
                        json.dumps(layout, indent=2, sort_keys=True))


# --------------------------------------------------------------------------- kqueue

class WatchSet:
    """kqueue wrapper over vnodes. `sync(paths)` reconciles the watch set."""

    def __init__(self) -> None:
        self.kq = select.kqueue()
        self.dirs: Dict[str, int] = {}
        self.files: Dict[str, int] = {}
        self._dir_inos: Dict[str, Tuple[int, int]] = {}
        self._file_inos: Dict[str, Tuple[int, int]] = {}
        self.signal_woke: bool = False
        self.stdin_ready: bool = False
        self.wakeup_ready: bool = False
        self._stdin_fd: Optional[int] = None
        self._task_wake_fd: Optional[int] = None
        self.fired_fds: set = set()

    def close(self) -> None:
        for fd in list(self.dirs.values()) + list(self.files.values()):
            try:
                os.close(fd)
            except OSError:
                pass
        self.dirs.clear()
        self.files.clear()
        self._dir_inos.clear()
        self._file_inos.clear()
        for fd in getattr(self, "_wake_fds", ()):
            try:
                os.close(fd)
            except OSError:
                pass
        self._wake_fds = ()
        self._wake_fd = None
        try:
            self.kq.close()
        except OSError:
            pass

    def _add(self, fd: int) -> None:
        try:
            self.kq.control(
                [select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                               flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                               fflags=_VNODE_FLAGS)],
                0, 0,
            )
        except OSError:
            pass

    @staticmethod
    def _path_ino(path: str) -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def sync(self, dirs: Sequence[Path], files: Sequence[Path]) -> None:
        # Preserve caller priority order (dict.fromkeys) so critical singleton
        # files at the head of `files` (state.db, state.db-wal, reviews.json)
        # are never dropped when len(files) exceeds _MAX_WATCH_FILES.
        want_dirs = list(dict.fromkeys(str(p) for p in dirs))
        want_files = list(dict.fromkeys(str(p) for p in files))
        want_dir_set = set(want_dirs)
        want_file_set = set(want_files)

        for path in list(self.dirs):
            cur_ino = self._path_ino(path) if path in want_dir_set else None
            if path not in want_dir_set or cur_ino is None or cur_ino != self._dir_inos.get(path):
                self._dir_inos.pop(path, None)
                try:
                    os.close(self.dirs.pop(path))
                except OSError:
                    pass
        for path in list(self.files):
            cur_ino = self._path_ino(path) if path in want_file_set else None
            if path not in want_file_set or cur_ino is None or cur_ino != self._file_inos.get(path):
                self._file_inos.pop(path, None)
                try:
                    os.close(self.files.pop(path))
                except OSError:
                    pass

        for path in want_dirs:
            if path in self.dirs or len(self.dirs) >= _MAX_WATCH_DIRS:
                continue
            try:
                fd = os.open(path, os.O_RDONLY)
                st = os.fstat(fd)
            except OSError:
                continue
            self.dirs[path] = fd
            self._dir_inos[path] = (st.st_dev, st.st_ino)
            self._add(fd)
        for path in want_files:
            if path in self.files or len(self.files) >= _MAX_WATCH_FILES:
                continue
            try:
                fd = os.open(path, os.O_RDONLY)
                st = os.fstat(fd)
            except OSError:
                continue
            self.files[path] = fd
            self._file_inos[path] = (st.st_dev, st.st_ino)
            self._add(fd)

    def wake_on_signal(self, signum: int) -> None:
        """Make ``wait`` return when ``signum`` arrives (a pane resize).

        The handler only writes a byte to a pipe that the kqueue watches, so
        nothing is raised into whatever the process happens to be doing.
        """
        import signal
        try:
            read_fd, write_fd = os.pipe()
            os.set_blocking(read_fd, False)
            os.set_blocking(write_fd, False)
            signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
            signal.signal(signum, lambda *_: None)
            self.kq.control([select.kevent(read_fd, filter=select.KQ_FILTER_READ,
                                           flags=select.KQ_EV_ADD)], 0, 0)
            self._wake_fd = read_fd
            self._wake_fds = (read_fd, write_fd)
        except (OSError, ValueError, AttributeError):
            self._wake_fd = None

    def _drain_wake(self) -> bool:
        fd = getattr(self, "_wake_fd", None)
        if fd is None:
            return False
        got = False
        try:
            while os.read(fd, 512):
                got = True
        except OSError:
            pass
        return got

    def watch_stdin(self, fd: int) -> None:
        """Watch ``fd`` for readable terminal input alongside file/dir vnodes."""
        try:
            self.kq.control(
                [select.kevent(fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)],
                0, 0,
            )
            self._stdin_fd = fd
        except (OSError, ValueError):
            self._stdin_fd = None

    def unwatch_stdin(self) -> None:
        fd = self._stdin_fd
        self._stdin_fd = None
        if fd is None:
            return
        try:
            self.kq.control(
                [select.kevent(fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_DELETE)],
                0, 0,
            )
        except (OSError, ValueError):
            pass

    def watch_wakeup(self, fd: int) -> None:
        """Watch a non-blocking pipe read fd for background task wakeups."""
        try:
            self.kq.control(
                [select.kevent(fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)],
                0, 0,
            )
            self._task_wake_fd = fd
        except (OSError, ValueError):
            self._task_wake_fd = None

    def unwatch_wakeup(self) -> None:
        fd = self._task_wake_fd
        self._task_wake_fd = None
        if fd is None:
            return
        try:
            self.kq.control(
                [select.kevent(fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_DELETE)],
                0, 0,
            )
        except (OSError, ValueError):
            pass

    def clear_fired(self) -> None:
        self.fired_fds.clear()

    def wait(self, timeout: Optional[float]) -> int:
        self.signal_woke = False
        self.stdin_ready = False
        self.wakeup_ready = False
        try:
            events = self.kq.control(None, 64, timeout)
        except OSError as exc:
            if exc.errno == errno.EINTR:
                self.signal_woke = self._drain_wake()
                return 0
            return 0
        for ev in events:
            self.fired_fds.add(ev.ident)
            if self._stdin_fd is not None and ev.ident == self._stdin_fd and ev.filter == select.KQ_FILTER_READ:
                self.stdin_ready = True
            if self._task_wake_fd is not None and ev.ident == self._task_wake_fd and ev.filter == select.KQ_FILTER_READ:
                self.wakeup_ready = True
        self.signal_woke = self._drain_wake()
        return len(events)

    def drain(self, quiet_for: float = _DEBOUNCE_S, max_wait: float = 0.35) -> None:
        """Coalesce a short burst of events into one render."""
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if not self.wait(quiet_for):
                return
            if self.stdin_ready or self.wakeup_ready or self.signal_woke:
                return


def collect_paths(
    home: Optional[Path] = None, *, include_db: bool = True
) -> Tuple[List[Path], List[Path]]:
    """Directories and files whose changes mean "state changed".

    Returned ``files`` are ordered by priority so ``WatchSet._MAX_WATCH_FILES``
    always retains ``state.db``/``state.db-wal``, ``reviews.json``, manifests,
    and active transcripts. Transcripts of already-completed delegations are
    not opened in kqueue: they are immutable once settled, and opening 150+
    historical log files per process wastes descriptors.
    """
    from .state import _manifest_has_live_task, db_delegations, hermes_home, live_root, read_manifest
    base = hermes_home(home)
    root = live_root(home)
    dirs: List[Path] = []
    files: List[Path] = []

    if include_db:
        if base.is_dir():
            dirs.append(base)
        db = base / "state.db"
        for suffix in ("", "-wal"):
            candidate = Path(str(db) + suffix)
            if candidate.exists():
                files.append(candidate)

    reviews = base / "cache" / STATE_DIR_NAME
    if reviews.is_dir():
        dirs.append(reviews)
        candidate = reviews / "reviews.json"
        if candidate.exists():
            files.append(candidate)

    esc_dir = base / "cache" / "escalation"
    if esc_dir.is_dir():
        dirs.append(esc_dir)
        esc_events = esc_dir / "events.jsonl"
        if esc_events.exists():
            files.append(esc_events)

    for ancestor in (root.parent.parent, root.parent):
        if ancestor.is_dir() and not root.is_dir():
            dirs.append(ancestor)

    manifests: List[Path] = []
    active_logs: List[Path] = []
    recent_logs: List[Path] = []
    if root.is_dir():
        dirs.append(root)
        try:
            all_children = [c for c in root.iterdir() if c.is_dir()]
        except OSError:
            all_children = []
        # Keep any live delegation dir even if >40 newer completed dirs exist,
        # plus the 40 newest dirs by mtime (with name tiebreaker).
        def _child_sort_key(p: Path) -> Tuple[int, str]:
            try:
                return (p.stat().st_mtime_ns, p.name)
            except OSError:
                return (0, p.name)

        all_children.sort(key=_child_sort_key, reverse=True)
        db_rows = db_delegations(home)
        selected: List[Path] = []
        for child in all_children:
            mp = child / "manifest.json"
            is_live = (not mp.is_file()) or _manifest_has_live_task(read_manifest(mp), db_rows=db_rows)
            if is_live or len(selected) < 40:
                selected.append(child)
        completed_with_logs = 0
        for child in selected:
            dirs.append(child)
            mp = child / "manifest.json"
            is_live = True
            if mp.is_file():
                manifests.append(mp)
                is_live = _manifest_has_live_task(read_manifest(mp), db_rows=db_rows)
            # Watch logs of all live delegations plus the 8 newest completed
            # delegations (matching RECENT_ROWS) so a late buffered flush after
            # completion still triggers an immediate coordinator pass, without
            # holding FDs open on dozens of older historical delegations.
            watch_logs = is_live or (include_db and completed_with_logs < 8)
            if not is_live and watch_logs:
                completed_with_logs += 1
            if watch_logs:
                try:
                    for entry in child.iterdir():
                        if entry.suffix == ".log":
                            (active_logs if is_live else recent_logs).append(entry)
                except OSError:
                    continue
    files.extend(manifests)
    files.extend(active_logs)
    files.extend(recent_logs)
    return dirs, files


# --------------------------------------------------------------------------- tabs

def _task_index(worker) -> int:
    try:
        return int(getattr(worker, "task_index", 0) or 0)
    except (TypeError, ValueError):
        return 0


def worker_order(workers: Sequence) -> List:
    """Chronological: oldest delegation first, task index ascending within one.

    Tabs are appended in this order, so the tab bar reads left to right in the
    order work was dispatched and a later worker never lands before an earlier
    one. Deliberately independent of run state: a worker that finishes keeps
    its place.
    """
    ordered = [w for w in workers if getattr(w, "key", "")]
    ordered.sort(key=lambda w: (str(getattr(w, "delegation_started", "") or ""),
                                str(getattr(w, "delegation_id", "") or ""),
                                _task_index(w)))
    return ordered


def _log_path(worker) -> Optional[str]:
    return getattr(worker, "log_path", None) or getattr(worker, "_log_path", None)


def _pane_env() -> Dict[str, str]:
    """Env for panes this process creates (forked from the server, not from us)."""
    from .env import pane_env
    return pane_env()


def tail_command(log_path: str) -> str:
    """Pane command for one transcript.

    The styled follower by default; plain ``tail -F`` when the reader asked for
    raw output or the follower cannot be located. Either way the pane shows the
    file Hermes wrote and nothing else.
    """
    if (os.environ.get("HERMES_TMUX_TRANSCRIPT") or "").strip().lower() == "raw":
        return "exec tail -n +1 -F %s" % shlex.quote(log_path)
    from .env import python, repo_root
    return "cd %s && exec %s -m hermes_tmux tail %s" % (
        shlex.quote(str(repo_root())), shlex.quote(python()), shlex.quote(log_path))


def _kind(worker, now=None) -> str:
    from datetime import datetime
    from . import labels
    from .render import _state_label
    return labels.state_kind(_state_label(worker, now or datetime.now()))


def tab_glyph(kind: str, ascii_mode: bool = False) -> str:
    """Coloured state glyph for the status line, as a tmux style string.

    ``push-default`` makes the tab's own style (the user's current-window
    highlight) the one ``default`` returns to, so colouring one glyph does not
    flatten the rest of the tab.
    """
    from . import labels
    return "#[push-default]#[fg=colour%d]%s#[default]#[pop-default]" % (
        labels.colour(kind), labels.glyph(kind, ascii_mode))


def pane_header(worker, kind: str, ascii_mode: bool = False) -> str:
    """Pane border text: state, the task in the parent's words, then details.

    A pane following a finished transcript looks exactly like one following a
    running transcript, so the header is what says whether the worker is still
    executing. It carries no clock: a header that ticks redraws the border
    every second for information the overview already shows.

    The text is a tmux conditional on the pane's own width with three
    variants, so a half-screen or quarter-screen client gets a shorter header
    from tmux itself and nothing here has to notice a resize.
    """
    from . import labels
    from .render import _ran_for
    sep = " | " if ascii_mode else " \u00b7 "
    ellipsis = "..." if ascii_mode else "\u2026"
    model = labels.model_short(getattr(worker, "model", None))
    timing = ""
    started = str(getattr(worker, "started", "") or "")
    reason = str(getattr(worker, "exit_reason", "") or "")
    if kind in ("run", "stall"):
        if len(started) >= 16:
            timing = "started %s" % started[11:16]
    else:
        ran = _ran_for(worker)
        timing = labels.duration(ran) if ran is not None else ""
        if reason and reason not in ("completed", "done", "success"):
            # How the run ended, in Hermes' own word. It says nothing about
            # whether the work is good; the transcript below does.
            timing = (timing + sep if timing else "") + reason
    tools = getattr(worker, "tool_count", 0) or 0
    key = "%s#%s" % (str(getattr(worker, "delegation_id", "?"))[-8:],
                     getattr(worker, "task_index", "?"))
    title = labels.title(getattr(worker, "goal", ""))

    def variant(word: bool, width: int, parts):
        """(tmux string, visible width) for one header variant."""
        meta = sep.join(part for part in parts if part)
        shown = labels.clip(title, width, ellipsis)
        state_text = labels.glyph(kind, ascii_mode) + ((" " + labels.word(kind)) if word else "")
        visible = (1 + labels.cell_width(state_text) + 2 + labels.cell_width(shown)
                   + ((2 + labels.cell_width(meta)) if meta else 0) + 1)
        # Explicit styles throughout: inside a border, `default` is the border's
        # own style, which is deliberately dim. `terminal` is the terminal's
        # foreground, so the title reads on light and dark themes alike;
        # details are a mid grey that works on both.
        text = " #[fg=colour%d#,bold]%s  #[fg=terminal#,bold]%s%s#[default] " % (
            labels.colour(kind), state_text, labels.tmux_escape(shown),
            ("  #[fg=colour246#,nobold]" + labels.tmux_escape(meta)) if meta else "")
        return text, visible

    controls_hint = "o Open | f Finder | c Copy" if ascii_mode else "o Open \u00b7 f Finder \u00b7 c Copy"
    variants = [
        variant(True, 84, [model, timing,
                           "%d tool%s" % (tools, "" if tools == 1 else "s") if tools else "",
                           key, controls_hint]),
        variant(True, 60, [model, timing, "o/f/c"]),
        variant(True, 46, [timing]),
    ]
    # Each variant is used only where it fits whole (its own width plus the
    # border's corner cells); below the last one, state glyph and title alone.
    out = variant(False, 30, [])[0]
    for text, visible in reversed(variants):
        out = "#{?#{e|>=:#{pane_width},%d},%s,%s}" % (visible + 4, text, out)
    return out


#: Room one worker tab can have on this client's status line: the client's
#: width less the session badge and clock (22) and two short windows that are
#: not worker tabs (the agent's own window and the overview, 26), shared
#: between the rest. With two windows or fewer the tab has the line to itself.
_TAB_ROOM = ("#{?#{e|>:#{session_windows},2},"
             "#{e|/:#{e|-:#{client_width},48},#{e|-:#{session_windows},2}},"
             "#{e|-:#{client_width},22}}")


def _fitted_name(ascii_mode: bool = False) -> str:
    """``#W`` truncated to what the status line of THIS client can afford.

    The window keeps one stable name; how much of it shows is decided by tmux
    per client when it draws the status line, so two clients of different
    widths on one session each get a tab bar that fits, and resizing a
    terminal renames nothing. The ladder is coarse on purpose: names change
    length at a few widths, not with every column.
    """
    mark = "..." if ascii_mode else "\u2026"

    def cut(width: int) -> str:
        return "#{=/%d/%s:window_name}" % (width, mark)

    # Below the last rung there is no room for a name at all: the tab is its
    # number and state glyph, which is still a click target and still says
    # whether the worker is running.
    out = ""
    for share, name in ((11, cut(5)), (14, cut(8)), (18, cut(12)), (24, cut(18)), (34, "#W")):
        out = "#{?#{e|>=:%s,%d},%s,%s}" % (_TAB_ROOM, share, name, out)
    return out


class TabFormatCache:
    """Session-global ``window-status-format`` values, read once per pass.

    ``window-status-format`` and ``window-status-current-format`` live on the
    SESSION, so they are the same string for every tab in one pass. Reading
    them per tab cost 14 ``show-options -gwv`` spawns per reconcile pass on a
    7-tab workspace for two values that only change on ``prefix r``. One cache
    per pass keeps that at two spawns and keeps the value consistent across the
    pass, which is what a single snapshot of the tab bar should be.

    Invalidation is explicit: a cache is only ever used for the pass that made
    it (``reconcile_tabs`` builds one), so a reloaded config is picked up by the
    next pass with no timer, generation counter, or cross-pass staleness.
    """

    def __init__(self, ascii_mode: bool = False) -> None:
        self.ascii_mode = bool(ascii_mode)
        self._raw: Dict[str, str] = {}
        self.spawns = 0

    @property
    def reads(self) -> int:
        return len(self._raw)

    def raw(self, option: str) -> str:
        if option not in self._raw:
            rc, out = tmuxio.run("show-options", "-gwv", option)
            self.spawns += 1
            self._raw[option] = out.rstrip("\n") if rc == 0 else ""
        return self._raw[option]

    def format(self, option: str, worker: bool = True) -> str:
        return _tab_format(option, self.ascii_mode, worker=worker, cache=self)


def _tab_format(option: str, ascii_mode: bool = False, worker: bool = True,
                cache: Optional["TabFormatCache"] = None) -> str:
    """The user's own tab format with our state glyph placed before the name.

    Derived from the global option instead of replaced, so our tabs follow the
    user's theme (index, flags, current-window highlight). A format with no
    ``#W`` is left alone: there is no name to decorate.
    """
    if cache is not None:
        fmt = cache.raw(option)
    else:
        rc, out = tmuxio.run("show-options", "-gwv", option)
        fmt = out.rstrip("\n") if rc == 0 else ""
    if "#W" not in fmt or "@hx_glyph" in fmt:
        return ""
    # The overview is one short name, so it only yields on a very narrow line.
    name = _fitted_name(ascii_mode) if worker else "#{?#{e|>=:#{client_width},72},#W,}"
    return fmt.replace("#W", "#{E:@hx_glyph} " + name, 1)


def decorate_window(window_id: str, header: bool = True,
                    ascii_mode: bool = False,
                    home: Optional[Path] = None,
                    formats: Optional[TabFormatCache] = None) -> None:
    """Window-scoped presentation for a window we created (never global)."""
    from . import closemark
    from .state import hermes_home
    tmuxio.window_option(window_id, "@hx_home", str(hermes_home(home)))
    cache = formats if formats is not None else TabFormatCache(ascii_mode)
    for option in ("window-status-format", "window-status-current-format"):
        fmt = cache.format(option, worker=header)
        # Worker tabs only, and only the tab in view: one quiet mark, and a
        # click aimed at another tab's name can never close it instead.
        if fmt and header and option == "window-status-current-format" and closemark.enabled():
            fmt = closemark.with_mark(fmt, window_id, ascii_mode)
        if fmt:
            tmuxio.window_option(window_id, option, fmt)
    if header:
        tmuxio.window_option(window_id, "pane-border-status", "top")
        tmuxio.window_option(window_id, "pane-border-format", "#{E:@hx_head}")
        tmuxio.window_option(window_id, "pane-active-border-style", "fg=colour238")
        tmuxio.window_option(window_id, "pane-border-style", "fg=colour238")
    else:
        tmuxio.window_option(window_id, "pane-border-status", "off")


def _set_if_changed(record: Dict, field: str, value: str, apply) -> bool:
    if record.get(field) == value:
        return False
    if apply(value):
        record[field] = value
        return True
    return False


def _active_window(session_id: str) -> str:
    """Window the reader is looking at, '' when nobody is attached."""
    out = tmuxio.format_of(session_id, "#{session_attached} #{window_id}")
    parts = out.split()
    if len(parts) != 2 or parts[0] in ("", "0"):
        return ""
    return parts[1]


def _windows_in_view(session_id: str) -> set:
    """Windows some reader is looking at: one per attached session of the group.

    Sessions of one group share the windows but each has its own current
    window, so a tab can be on screen in a second terminal while the session
    the workspace is anchored to shows something else.
    """
    views = {_active_window(sid) for sid in (tmuxio.group_sessions(session_id) or [session_id])}
    views.discard("")
    return views


def _settled_at(worker, now: Optional[float] = None) -> Optional[float]:
    from .render import _SKEW_TOLERANCE_S, _activity_at
    activity = _activity_at(worker)
    if activity is None:
        return None
    ts = activity.timestamp()
    now_ts = time.time() if now is None else float(now)
    if ts > now_ts + _SKEW_TOLERANCE_S:
        return None
    return min(ts, now_ts)


class TabSnapshot:
    """One ``list-panes -a`` read of the whole server, reused for a pass.

    The tab bar needs three facts per tab: does this pane still exist, which
    window is it in now, and does that window still exist. Asking tmux once per
    tab per fact cost 15 ``display-message`` spawns a pass. ``list-panes -a``
    answers all three for every tab in one spawn, and answers them from ONE
    consistent view of the pane table instead of seven slightly different ones.

    A snapshot is only trusted for a "yes". tmux failing mid-pass, or a pane
    table that does not mention a pane, is not on its own evidence that live
    work is gone: callers confirm a "no" against the pane itself. That keeps the
    original robustness rule (one failed tmux call can never retire a tab).
    """

    FMT = "#{pane_id}\t#{window_id}"

    def __init__(self, rows: Iterable[Tuple[str, str]]) -> None:
        self.panes: Dict[str, str] = {}
        self.windows: Dict[str, set] = {}
        for pane_id, window_id in rows:
            self.panes[pane_id] = window_id
            self.windows.setdefault(window_id, set()).add(pane_id)

    @classmethod
    def read(cls) -> Optional["TabSnapshot"]:
        """Snapshot the server, or None when tmux did not answer."""
        rc, out = tmuxio.run("list-panes", "-a", "-F", cls.FMT)
        if rc != 0:
            return None
        rows = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0] and parts[1]:
                rows.append((parts[0], parts[1]))
        return cls(rows)

    def has_pane(self, pane_id: str) -> bool:
        return bool(pane_id) and pane_id in self.panes

    def window_of(self, pane_id: str) -> Optional[str]:
        return self.panes.get(pane_id)

    def has_window(self, window_id: str) -> bool:
        return bool(window_id) and window_id in self.windows


def reconcile_tabs(key: str, workers: Sequence, home: Optional[Path] = None,
                   now: Optional[float] = None) -> Dict:
    """Give live work a tab each, and let finished work leave.

    Rules, all of them about not surprising the reader:

    * one worker, one window, one pane, named after the task. A tab is created
      once, appended at the end, and never renamed or moved; only its state
      glyph and pane header change;
    * a worker gets a tab while it runs. Work that had already finished when
      the workspace came up is history and gets no tab;
    * a finished worker keeps its tab for ``LINGER_S`` after it settled or was
      last looked at, and is never retired while it is the window in view. A
      failure keeps its tab until someone has looked at it (or it goes stale);
    * a tab the reader closed stays closed. ``hermes-tmux open`` brings one back;
    * at ``MAX_TABS`` a running worker takes the place of the oldest finished
      tab; running tabs are never closed to make room;
    * only panes proven to be ours are closed. A tab the reader split keeps
      their pane and is forgotten by the layout instead of being torn down.
    """
    from . import labels
    from .render import ATTENTION_TTL_S

    now = time.time() if now is None else now
    linger = linger_s()
    layout = read_layout(key, home)
    session_id = layout.get("session_id") or tmuxio.current_session_id() or ""
    created = float(layout.get("created") or now)
    ascii_mode = bool(layout.get("ascii"))
    tabs: Dict[str, Dict] = {str(k): dict(v) for k, v in (layout.get("tabs") or {}).items()
                             if isinstance(v, dict)}
    dismissed: Dict[str, float] = dict(layout.get("dismissed") or {})
    before = json.dumps([tabs, dismissed], sort_keys=True)
    tabs0 = json.loads(json.dumps(tabs))
    dismissed0 = dict(dismissed)
    by_key = {str(getattr(w, "key", "")): w for w in workers if getattr(w, "key", "")}

    # 1. A tab whose pane is gone was closed by the reader (or died). Either
    #    way it is not reopened behind their back. Pane ids are unique per
    #    server only, so ownership is checked, not assumed.
    #    A pane the reader moved into another window (join-pane) is theirs to
    #    place: the tab is forgotten, the pane is left running, and nothing is
    #    ever written to the window it now lives in.
    #
    #    Existence, current window, and window existence come from ONE
    #    `list-panes -a` read of the server instead of a display-message
    #    cascade per tab. Ownership still needs the target's own option
    #    (`show-options -p`), so it is read once per tab and memoised: a pane
    #    shared by two tabs, or a window shared by several, costs one call.
    snapshot = TabSnapshot.read()
    owned_panes: Dict[str, bool] = {}
    owned_windows: Dict[str, bool] = {}

    def _pane_ours(pane_id: str) -> bool:
        if pane_id not in owned_panes:
            owned_panes[pane_id] = _twice(tmuxio.owns_pane, pane_id)
        return owned_panes[pane_id]

    def _window_ours(window_id: str) -> bool:
        if window_id not in owned_windows:
            owned_windows[window_id] = _twice(tmuxio.owns_window, window_id)
        return owned_windows[window_id]

    unknown = set()
    for wkey in list(tabs):
        pane_id = tabs[wkey].get("pane") or ""
        window_id = tabs[wkey].get("window") or ""
        # A "no" forgets a tab for good, so it is asked twice: one failed tmux
        # call must not hide live work. The snapshot can only shorten the "yes"
        # path; a pane it does not mention is confirmed against the pane.
        if snapshot is not None and snapshot.has_pane(pane_id):
            exists = True
        else:
            exists = _twice(tmuxio.pane_exists, pane_id)
        if not exists or not _pane_ours(pane_id):
            tabs.pop(wkey)
            dismissed[wkey] = now
            continue
        live = snapshot.window_of(pane_id) if snapshot is not None else ""
        if not live:
            # tmux did not answer. That is not evidence the pane moved: leave
            # the tab exactly as it is for this pass and touch nothing.
            unknown.add(wkey)
        elif live != window_id or not _window_ours(window_id):
            tabs.pop(wkey)
            dismissed[wkey] = now

    # 2. Looking at a tab acknowledges it and restarts its linger clock.
    active = _windows_in_view(session_id) if tabs else set()
    for wkey, tab in tabs.items():
        if tab.get("window") in active:
            tab["seen"] = now

    # 3. Note when each tab's worker settled (coordinator clock, so linger is
    #    immune to transcript timestamps that carry no date).
    kinds: Dict[str, str] = {}
    for wkey, tab in tabs.items():
        worker = by_key.get(wkey)
        if worker is None:
            # Missing from the list is not evidence the work finished. A wholly
            # empty read (locked DB, hiccup) is "unknown": leave every tab as it
            # was so a transient outage cannot retire live work. When the list is
            # non-empty but THIS worker is absent (pruned, or stranded past the
            # load window), start a missing clock; only after ATTENTION_TTL_S does
            # it become retirable, so a zombie tab cannot starve MAX_TABS forever.
            if by_key:
                tab.setdefault("missing_since", now)
                if now - tab["missing_since"] > ATTENTION_TTL_S and "settled" not in tab:
                    tab["settled"] = now
            continue
        tab.pop("missing_since", None)
        kind = _kind(worker)
        kinds[wkey] = kind
        if kind in ("run", "stall"):
            tab.pop("settled", None)
        elif "settled" not in tab:
            tab["settled"] = now

    def _retire(wkey: str) -> bool:
        tab = tabs[wkey]
        closed, _why = tmuxio.close_pane(tab.get("pane") or "")
        if closed or not tmuxio.pane_exists(tab.get("pane") or ""):
            tabs.pop(wkey)
            dismissed[wkey] = now
            return True
        return False

    def _retirable(wkey: str) -> bool:
        tab = tabs[wkey]
        return ("settled" in tab and not tab.get("pinned")
                and tab.get("window") not in active and wkey not in unknown)

    # 4. Let finished work leave. A wholly empty read is "unknown", not "all
    #    finished": skip retirement so a transient outage cannot close tabs.
    for wkey in list(tabs):
        if not by_key:
            break
        if not _retirable(wkey):
            continue
        tab = tabs[wkey]
        if kinds.get(wkey) == "fail" and "seen" not in tab:
            if now - tab["settled"] > ATTENTION_TTL_S:
                _retire(wkey)
            continue
        if now - max(tab["settled"], tab.get("seen", 0.0)) > linger:
            _retire(wkey)

    # 5. Open tabs for new work, oldest first.
    format_cache: Optional[TabFormatCache] = None
    for worker in worker_order(workers):
        wkey = str(getattr(worker, "key", ""))
        log_path = _log_path(worker)
        if not log_path or wkey in tabs or wkey in dismissed:
            continue
        kind = _kind(worker)
        running = kind in ("run", "stall")
        settled = None
        if not running:
            settled = _settled_at(worker, now=now)
            # Finished before this workspace existed, or long enough ago that
            # its linger would already be over: history, not a tab.
            if settled is None or settled < created or now - settled > linger:
                continue
        if len(tabs) >= MAX_TABS:
            if not running:
                continue
            victims = sorted((k for k in tabs if _retirable(k)),
                             key=lambda k: tabs[k]["settled"])
            if not victims or not _retire(victims[0]):
                continue              # every tab is live work: nothing to evict
        siblings = [getattr(w, "goal", "") for w in workers
                    if getattr(w, "delegation_id", None) == getattr(worker, "delegation_id", "")
                    and getattr(w, "key", "") != wkey]
        name = tmuxio.free_window_name(
            session_id, labels.tab_label(getattr(worker, "goal", ""), siblings,
                                         ascii_mode=ascii_mode))
        window_id = tmuxio.new_window(session_id, name, cwd=str(Path.home()),
                                      command=tail_command(log_path), env=_pane_env())
        if not window_id:
            continue
        panes = tmuxio.wait_for_panes(window_id)
        if not panes:
            continue
        if format_cache is None:
            # Session-global tab formats: read once and reused for every window
            # this pass decorates, instead of twice per window.
            format_cache = TabFormatCache(ascii_mode)
        decorate_window(window_id, ascii_mode=ascii_mode, home=home,
                        formats=format_cache)
        tabs[wkey] = {"window": window_id, "pane": panes[0]["pane_id"], "opened": now}
        if settled is not None:
            tabs[wkey]["settled"] = now
        kinds[wkey] = kind

    # 6. State glyph and header. Written only when they change, so an idle
    #    workspace issues no tmux commands for decoration.
    for wkey, tab in tabs.items():
        worker = by_key.get(wkey)
        if worker is None or wkey in unknown:
            continue
        kind = kinds.get(wkey) or _kind(worker)
        _set_if_changed(tab, "glyph", tab_glyph(kind, ascii_mode),
                        lambda value, t=tab: tmuxio.window_option(t["window"], "@hx_glyph", value))
        _set_if_changed(tab, "head", pane_header(worker, kind, ascii_mode),
                        lambda value, t=tab: tmuxio.pane_option(t["pane"], "@hx_head", value))

    # A dismissal only matters while the worker can still be listed.
    for wkey in list(dismissed):
        if wkey not in by_key:
            dismissed.pop(wkey)

    if json.dumps([tabs, dismissed], sort_keys=True) != before:
        def _apply(current: Dict) -> Dict:
            # This pass read the layout before doing seconds of tmux work.
            # `open` may have published a tab in the meantime, so only what
            # THIS pass changed is written; replacing both maps wholesale
            # would revert that record, and the next pass would then open a
            # second window for the same worker.
            duplicated.extend(_merge(current.setdefault("tabs", {}), tabs0, tabs))
            _merge(current.setdefault("dismissed", {}), dismissed0, dismissed,
                   blocked=current["tabs"])
            return current
        duplicated: List[str] = []
        layout = update_layout(key, _apply, home)
        # `open` created the same worker's first tab while this pass was
        # creating one too. The reader's tab is the one recorded; the pane this
        # pass made is closed so the worker is not shown twice.
        for wkey in duplicated:
            tmuxio.close_pane(tabs[wkey].get("pane") or "")
    return layout


def _twice(check, target: str) -> bool:
    return bool(check(target)) or bool(check(target))


def _merge(current: Dict, before: Dict, after: Dict,
           blocked: Optional[Dict] = None) -> List[str]:
    """Apply the difference ``before -> after`` to ``current`` in place.

    A key this pass added or changed is written; a key it removed is removed
    only if nobody else touched it since ``before``; a key someone else added
    is left alone. ``blocked`` names keys that must not be added (a worker
    that has a live tab again is not dismissed).

    Returns the keys this pass added that someone else had already added: the
    other record stands, and the caller owns cleaning up what it built.
    """
    lost: List[str] = []
    for name, value in after.items():
        if before.get(name) == value:
            continue
        if name not in before and name in current and current[name] != value:
            lost.append(name)
            continue
        if not (blocked and name in blocked and name not in before):
            current[name] = value
    for name, value in before.items():
        if name not in after and current.get(name) == value:
            current.pop(name, None)
    return lost


def seen_keys(layout: Dict) -> List[str]:
    """Workers whose tab has been looked at, or closed by the reader."""
    keys = [k for k, tab in (layout.get("tabs") or {}).items()
            if isinstance(tab, dict) and "seen" in tab]
    return keys + list((layout.get("dismissed") or {}).keys())


def tab_indexes(layout: Dict) -> Dict[str, str]:
    """worker key -> tmux window index of its tab (what the status line shows)."""
    tabs = layout.get("tabs") or {}
    if not tabs:
        return {}
    index_of = {win["window_id"]: win["index"]
                for win in tmuxio.list_windows(layout.get("session_id") or "")}
    return {wkey: index_of[tab.get("window")] for wkey, tab in tabs.items()
            if isinstance(tab, dict) and tab.get("window") in index_of}


def overview_glyph(workers: Sequence, layout: Dict, ascii_mode: bool = False) -> str:
    """Badge on the overview tab: running count, and what needs a look."""
    from . import labels
    from . import render as render_mod
    counts = render_mod.summary(render_mod.classify(
        workers, seen=seen_keys(layout), since=layout.get("created")))
    parts = []
    if counts["running"]:
        parts.append("#[fg=colour%d]%s%d" % (labels.colour("run"),
                                             labels.glyph("run", ascii_mode), counts["running"]))
    if counts.get("stalled"):
        parts.append("#[fg=colour%d]%s%d" % (labels.colour("stall"),
                                             labels.glyph("stall", ascii_mode), counts["stalled"]))
    if counts["attention"]:
        parts.append("#[fg=colour%d]%s%d" % (labels.colour("fail"),
                                             labels.glyph("fail", ascii_mode), counts["attention"]))
    if not parts:
        parts.append("#[fg=colour244]%s" % ("-" if ascii_mode else "\u25cb"))
    return "#[push-default]" + " ".join(parts) + "#[default]#[pop-default]"


def load_view(key: str, home: Optional[Path] = None) -> Tuple[List, str, Dict]:
    """(workers, failure note, layout) for one render."""
    from . import state as state_mod
    note = ""
    try:
        workers = state_mod.load_workers(home)
    except Exception as exc:                      # pragma: no cover - defensive
        workers = []
        # Never present a reader crash as "no delegations": that is a different,
        # wrong claim. Say what failed.
        note = "state reader failed: %s" % (exc,)
    return workers, note, read_layout(key, home)


def compose(key: str, home: Optional[Path] = None, session_label: str = "",
            width: int = 110, height: Optional[int] = None,
            colour: bool = False, *,
            preloaded: Optional[Tuple[Sequence, str, Dict]] = None,
            selected_key: Optional[str] = None,
            controls: bool = False,
            status_message: str = "",
            status_error: bool = False,
            hit_map: Optional[Dict] = None) -> str:
    """The overview text for this session at the given size."""
    from . import render as render_mod
    from .state import live_root
    workers, note, layout = preloaded if preloaded is not None else load_view(key, home)
    try:
        return render_mod.render(
            workers, width=width, height=height, session_label=session_label,
            live_root=str(live_root(home)), note=note, colour=colour,
            tabs=tab_indexes(layout), seen=seen_keys(layout),
            since=layout.get("created"), ascii_mode=bool(layout.get("ascii")),
            selected_key=selected_key, controls=controls,
            status_message=status_message, status_error=status_error,
            hit_map=hit_map)
    except Exception:
        return render_mod.render_empty(width=width, height=height,
                                       live_root=str(live_root(home)),
                                       note=note or "overview renderer failed",
                                       colour=colour, controls=controls,
                                       status_message=status_message,
                                       status_error=status_error,
                                       hit_map=hit_map)


def render_and_publish(key: str, home: Optional[Path] = None,
                       session_label: str = "", *,
                       preloaded: Optional[Tuple[Sequence, str, Dict]] = None) -> str:
    """Write the plain overview to render.txt; the pane redraws when it changes."""
    text = compose(key, home, session_label, preloaded=preloaded)
    current = ""
    try:
        current = render_path(key, home).read_text(encoding="utf-8")
    except OSError:
        pass
    if text != current:
        atomic_write(render_path(key, home), text)
    return text


def run_watch(home: Optional[Path] = None, key: Optional[str] = None) -> int:
    """Main loop of the coordinator. Returns an exit code."""
    if not enabled():
        return 0
    # `key` comes from the caller that built the layout: a run-shell child has
    # no TMUX_PANE and would otherwise derive a key nothing else uses.
    key = key or tmuxio.session_key()
    sdir = session_dir(key, home)
    try:
        sdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 1

    lock_file = None
    try:
        lock_file = open(lock_path(key, home), "a+")
        locked = False
        # Retry briefly so a microsecond `coordinator_alive` / `_lock_held`
        # probe cannot cause a newly launched coordinator to exit at startup.
        for attempt in range(5):
            try:
                _watch_lock_op(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except (OSError, IOError):
                if attempt < 4:
                    time.sleep(0.02)
        if not locked:
            lock_file.close()
            return 0  # another coordinator genuinely owns this session
    except (OSError, IOError):
        return 0

    pid_path(key, home).write_text(str(os.getpid()), encoding="utf-8")
    # `down` stops this process with SIGTERM. Leaving through the normal exit
    # path releases the lock and pid file, and ends 0.
    import signal

    def _stop(*_args):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _stop)
    except (OSError, ValueError):
        pass
    # The server that owns us. A tmux server that dies without killing its jobs
    # (crash, SIGKILL) leaves this process running while a NEW server answers on
    # the same socket; that server's window ids come from a different sequence,
    # so continuing to reconcile would rename or split into windows we never
    # created. Identity is the server pid, not the socket path.
    owner_pid = tmuxio.server_pid()
    layout = read_layout(key, home)
    session_label = layout.get("session_name") or tmuxio.current_session_name() or ""

    from .state import NON_TERMINAL_DB_STATES, db_delegations, hermes_home, live_root
    base = hermes_home(home)
    watcher = WatchSet()
    last_pass_mono = 0.0
    last_full_pass_mono = 0.0
    last_liveness_mono = time.monotonic()
    workers: List = []
    last_db_rows: Optional[Dict] = None
    note = ""
    reload_state = True
    last_reload_mono = time.monotonic()
    dirs: List[Path] = []
    files: List[Path] = []
    badge = ""
    try:
        while True:
            last_pass_mono = time.monotonic()
            last_full_pass_mono = last_pass_mono
            # Reconcile BEFORE blocking. The first pass must run immediately:
            # `up` starts this process after writing the layout, and a delegation
            # that already existed raised no vnode event, so waiting first would
            # leave worker tabs unbuilt for a whole wake interval.
            if reload_state:
                dirs, files = collect_paths(home)
                watcher.sync(dirs, files)
                note = ""
                try:
                    from . import state as state_mod
                    last_db_rows = db_delegations(home)
                    workers = state_mod.load_workers(home)
                except Exception as exc:
                    workers = []
                    note = "state reader failed: %s" % (exc,)
            # A timer wake reuses the loaded records: it exists to notice which
            # tab is in view and to retire finished tabs, not to re-read state.
            layout = reconcile_tabs(key, workers, home)
            # Keep permanent `hx:mail` and `hx:processes` alive across crashes without stealing focus.
            # Re-verify server ownership before mutating layout/windows so a coordinator racing
            # `kill-server` + server restart never creates windows on the new server or rewrites old layout.json.
            aux_sid = layout.get("session_id") or ""
            for aux_role, after_fallback in (("mail", None), ("processes", "mail")):
                aux_wid = ((layout.get("aux") or {}).get(aux_role)) or ""
                if aux_sid and (
                    not aux_wid
                    or not tmuxio.window_exists(aux_wid)
                    or not any(p["ours"] for p in tmuxio.list_panes(aux_wid))
                ):
                    live_srv = tmuxio.server_pid()
                    if owner_pid and live_srv != owner_pid:
                        return 0
                    if not tmuxio.session_alive(aux_sid):
                        return 0
                    from . import cli as cli_mod
                    after_wid = (
                        ((layout.get("aux") or {}).get(after_fallback))
                        if after_fallback else None
                    ) or layout.get("workers_window")
                    restored_wid, _ = cli_mod.ensure_aux_window(
                        key, aux_sid, aux_role, focus=False,
                        after_window=after_wid, home=home,
                        owner_pid=owner_pid,
                    )
                    if restored_wid:
                        layout.setdefault("aux", {})[aux_role] = restored_wid
            render_and_publish(key, home, session_label, preloaded=(workers, note, layout))
            window_id = layout.get("workers_window")
            # Decorating is a write to someone else's window if that id names a
            # foreign window on a new server; check `want != badge` first so an
            # unchanged overview issues zero tmux subprocesses.
            if window_id:
                want = overview_glyph(workers, layout, bool(layout.get("ascii")))
                if want != badge and tmuxio.owns_window(window_id):
                    if tmuxio.window_option(window_id, "@hx_glyph", want):
                        badge = want

            while True:
                watcher.clear_fired()
                pending = any("settled" in tab for tab in (layout.get("tabs") or {}).values()
                              if isinstance(tab, dict))
                running = any(
                    (getattr(w, "state", "") or "").lower() in NON_TERMINAL_DB_STATES
                    for w in workers
                )
                fired = watcher.wait(_TICK_S if (pending or running) else _SESSION_CHECK_S)
                if fired:
                    rem = _MIN_RENDER_INTERVAL_S - (time.monotonic() - last_pass_mono)
                    if rem > 0:
                        while True:
                            rem = _MIN_RENDER_INTERVAL_S - (time.monotonic() - last_pass_mono)
                            if rem <= 0:
                                break
                            time.sleep(min(rem, 0.25))
                        watcher.wait(0)
                    else:
                        watcher.drain()
                    last_pass_mono = time.monotonic()

                    # Fast-path: parent Hermes writes to `messages`/`sessions` in
                    # state.db-wal many times per second while chatting. When ONLY
                    # home/state.db/state.db-wal fds fired (and live_root already
                    # exists as its own watched dir) and `async_delegations` rows
                    # are unchanged, skip full worker reload and tmux subprocesses.
                    db_only_fds = set()
                    for p_str in (str(base), str(base / "state.db"), str(base / "state.db-wal")):
                        if p_str in watcher.dirs:
                            db_only_fds.add(watcher.dirs[p_str])
                        if p_str in watcher.files:
                            db_only_fds.add(watcher.files[p_str])
                    max_skip = _TICK_S if (pending or running) else _SESSION_CHECK_S
                    if (
                        last_db_rows is not None
                        and live_root(home).is_dir()
                        and (time.monotonic() - last_full_pass_mono) < max_skip
                        and watcher.fired_fds
                        and watcher.fired_fds.issubset(db_only_fds)
                        and db_delegations(home) == last_db_rows
                    ):
                        if time.monotonic() - last_liveness_mono >= _TICK_S:
                            last_liveness_mono = time.monotonic()
                            live_pid = tmuxio.server_pid()
                            if owner_pid and live_pid and live_pid != owner_pid:
                                return 0
                            sid = layout.get("session_id") or ""
                            if not sid or not tmuxio.session_alive(sid):
                                return 0
                        continue
                    reload_state = True
                else:
                    # Nothing changed on disk.
                    # On a pure idle timer wake (no running workers and no tabs
                    # lingering for retirement), verify tmux server/session
                    # liveness and stay parked inside the wait loop without
                    # running reconcile_tabs or render_and_publish.
                    if not pending and not running:
                        last_liveness_mono = time.monotonic()
                        live_pid = tmuxio.server_pid()
                        if owner_pid and live_pid and live_pid != owner_pid:
                            return 0
                        sid = layout.get("session_id") or ""
                        if not sid or not tmuxio.session_alive(sid):
                            return 0
                        continue
                    reload_state = time.monotonic() - last_reload_mono >= _SESSION_CHECK_S
                last_liveness_mono = time.monotonic()
                live_pid = tmuxio.server_pid()
                if owner_pid and live_pid and live_pid != owner_pid:
                    return 0          # a different server now answers this socket
                sid = layout.get("session_id") or ""
                if not sid or not tmuxio.session_alive(sid):
                    return 0          # the session this coordinator serves is gone
                if reload_state:
                    last_reload_mono = time.monotonic()
                break
    except KeyboardInterrupt:
        return 0
    finally:
        watcher.close()
        try:
            # Only retire the pid file if it still names this process: a restarted
            # watcher may already have written its own pid here.
            pid_file = pid_path(key, home)
            if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
        if lock_file is not None:
            try:
                _watch_lock_op(lock_file.fileno(), fcntl.LOCK_UN)
                lock_file.close()
            except (OSError, IOError):
                pass


# --------------------------------------------------------------------------- follow

def _draw(text: str, pane_id: str, size: Optional[Tuple[int, int]] = None) -> None:
    width, height = size if size is not None else tmuxio.pane_size(pane_id)
    lines = text.splitlines()
    if len(lines) > height:
        lines = lines[:height]
    buf = ["\033[?25l\033[H"]
    for index, line in enumerate(lines):
        buf.append(line)                     # already fitted by the renderer
        buf.append("\033[K")
        # No newline after the last line: with one, writing exactly `height`
        # lines scrolls the pane by one row and the title (running/total, age)
        # silently disappears, which reads as a frozen overview.
        if index < len(lines) - 1:
            buf.append("\r\n")
    buf.append("\033[J")
    try:
        sys.stdout.write("".join(buf))
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def compose_for_pane(home: Optional[Path] = None, session_label: str = "",
                     pane_id: str = "", key: str = "", *,
                     size: Optional[Tuple[int, int]] = None,
                     selected_key: Optional[str] = None,
                     controls: bool = False,
                     status_message: str = "",
                     status_error: bool = False,
                     hit_map: Optional[Dict] = None) -> str:
    """Render the overview at this pane's size, in colour when it can show it.

    The pane is the only consumer that knows its own size; ``render.txt`` stays
    the shared plain copy and doubles as the coordinator's redraw signal.
    """
    from .transcript import colour_enabled
    width, height = (size if size is not None
                     else (tmuxio.pane_size(pane_id) if pane_id else (110, None)))
    return compose(key, home, session_label, width=width, height=height,
                   colour=bool(pane_id) and colour_enabled(),
                   selected_key=selected_key, controls=controls,
                   status_message=status_message, status_error=status_error,
                   hit_map=hit_map)


def _step_selection(order: Sequence[str], current: Optional[str], delta: int) -> Optional[str]:
    if not order:
        return None
    if current not in order:
        return order[0]
    idx = order.index(current)
    return order[(idx + delta) % len(order)]


def _hit_control(hit_map: Dict, col: int, row: int) -> Optional[str]:
    for action, (brow, c1, c2) in (hit_map.get("controls") or {}).items():
        if row == brow and c1 <= col <= c2:
            return action
    return None


_FOLLOW_TMUX_PROBE_INTERVAL_S = 2.0


def _stdout_size() -> Optional[Tuple[int, int]]:
    """The pane's own tty size, read in-process; None when stdout is not a tty."""
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        return None
    if size.columns <= 0 or size.lines <= 0:
        return None
    return (int(size.columns), int(size.lines))


class _PathSetCache:
    """The follow pane's watch set, re-derived only when it can change.

    ``collect_paths`` walks the live root (120 delegation dirs: 24.7 ms
    measured) and is only needed when the SET of paths changes — a delegation
    appearing or leaving, or the coordinator's DB watch toggling. A transcript
    append deep inside an existing dir does not change the set, and neither does
    a timer wake. The live root's ``(dev, ino, mtime_ns)`` is the invalidation
    key: adding or removing a subdirectory writes the root, writing a file
    inside one does not.

    Invalidation rules, all local to this object: ``stale()`` compares the root
    signature; ``invalidate()`` is the coordinator-reload escape hatch; a first
    pass has nothing cached and is therefore always stale.
    """

    def __init__(self) -> None:
        self.dirs: List[Path] = []
        self.files: List[Path] = []
        self._key: Optional[Tuple[int, int, int, bool]] = None
        self.valid = False

    @staticmethod
    def _root_key(home: Optional[Path], include_db: bool) -> Optional[Tuple[int, int, int, bool]]:
        from .state import live_root
        try:
            st = os.stat(live_root(home))
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_mtime_ns, bool(include_db))

    def stale(self, home: Optional[Path] = None, *, include_db: bool = True) -> bool:
        return (not self.valid) or self._key != self._root_key(home, include_db)

    def remember(self, home: Optional[Path], *, include_db: bool,
                 dirs: Sequence[Path], files: Sequence[Path]) -> None:
        self.dirs = list(dirs)
        self.files = list(files)
        self._key = self._root_key(home, include_db)
        self.valid = True

    def invalidate(self) -> None:
        self.valid = False


def _drain_fd(fd: Optional[int]) -> bool:
    if fd is None:
        return False
    drained = False
    while True:
        try:
            chunk = os.read(fd, 512)
            if not chunk:
                break
            drained = True
        except BlockingIOError:
            break
        except OSError:
            break
    return drained


class _PaneProbeCache:
    """Throttles tmux pane probes and keeps the pane size out of the tmux path.

    * **size** is the pane's own tty: ``os.get_terminal_size(sys.stdout.fileno())``
      read in-process, invalidated by ``SIGWINCH``. That replaced a
      ``tmux display-message`` every 2.0 s. tmux is asked only when stdout is not
      a tty (redirected output, a test harness), which keeps the old accuracy
      where the tty is not ours to read.
    * **liveness and visibility** are answered by ONE ``display-message`` per
      probe interval: ``#{pane_id} #{window_active} #{session_attached}``. Asking
      for both together means the detached-pane gate costs no extra spawn on top
      of the liveness probe that was already there.
    """

    def __init__(self, pane_id: str, probe_interval_s: float = _FOLLOW_TMUX_PROBE_INTERVAL_S) -> None:
        self.pane_id = pane_id
        self.probe_interval_s = float(probe_interval_s)
        self.last_exists_at: Optional[float] = None
        self.last_size_at: Optional[float] = None
        self.size: Optional[Tuple[int, int]] = None
        self.size_dirty: bool = True
        self.visible: bool = True
        self.spawns: int = 0

    def invalidate_size(self) -> None:
        self.size_dirty = True

    def check_exists(
        self,
        now: float,
        exists_fn: Optional[Callable[[str], bool]] = None,
    ) -> bool:
        if not self.pane_id:
            return True
        if self.last_exists_at is None or (now - self.last_exists_at) >= self.probe_interval_s:
            self.last_exists_at = now
            fn = tmuxio.pane_exists if exists_fn is None else exists_fn
            return bool(fn(self.pane_id))
        return True

    def probe(
        self,
        now: float,
        meta_fn: Optional[Callable[[str], Tuple[bool, bool]]] = None,
    ) -> Tuple[bool, bool]:
        """``(pane_alive, visible)``, at most one tmux call per probe interval.

        Both default to True on any doubt: a transient tmux failure must never
        make a live pane stop drawing (fail-open, same rule as
        ``tui.is_tmux_pane_visible``).
        """
        if not self.pane_id:
            return True, True
        if self.last_exists_at is None or (now - self.last_exists_at) >= self.probe_interval_s:
            self.last_exists_at = now
            fn = _probe_pane_meta if meta_fn is None else meta_fn
            self.spawns += 1
            alive, visible = bool(True), bool(True)
            try:
                alive, visible = fn(self.pane_id)
            except Exception:
                alive, visible = True, True
            self.visible = bool(visible)
            return bool(alive), self.visible
        return True, self.visible

    def get_size(
        self,
        now: float,
        size_fn: Optional[Callable[[str], Tuple[int, int]]] = None,
    ) -> Optional[Tuple[int, int]]:
        """The pane size. No timer: the tty answers whenever it is invalidated."""
        if not self.pane_id:
            return None
        if size_fn is None:
            # The pane's stdout IS the tty, so its size is the pane size. A
            # SIGWINCH sets size_dirty; nothing here needs a 2 s poll.
            if not self.size_dirty and self.size is not None:
                return self.size
            size = _stdout_size()
            if size is not None:
                self.size = size
                self.size_dirty = False
                self.last_size_at = now
                return self.size
            # Not a tty (redirected, or a harness): tmux is the authority, on
            # the old throttle so a pipe cannot stampede it.
            if (
                self.size is not None
                and not self.size_dirty
                and self.last_size_at is not None
                and (now - self.last_size_at) < self.probe_interval_s
            ):
                return self.size
        elif (
            self.size is not None
            and not self.size_dirty
            and self.last_size_at is not None
            and (now - self.last_size_at) < self.probe_interval_s
        ):
            return self.size
        fn = tmuxio.pane_size if size_fn is None else size_fn
        self.size = fn(self.pane_id)
        self.last_size_at = now
        self.size_dirty = False
        return self.size


def _follow_timeout(has_live: bool, visible: bool,
                    status_until: float = 0.0, interactive: bool = True,
                    now: Optional[float] = None) -> float:
    """How long ``run_follow`` may block before it must look again.

    Rules, one per input:
    * work running -> the fast cadence, idle -> the slow one;
    * an unseen pane with no input channel -> the slow cadence regardless of
      work: there is no reader and nothing to type, and SIGWINCH/reattach
      redraws at once. A pane that still has an interactive stdin keeps the
      normal cadence, because a keystroke can arrive on a detached session
      (tmux ``send-keys``, a script) and must be answered promptly;
    * a status line with an expiry -> never sleep past it.
    """
    timeout = _FOLLOW_RUNNING_WAKE_S if has_live else _FOLLOW_WAKE_S
    if not visible and not interactive:
        timeout = max(timeout, _FOLLOW_WAKE_S)
    if status_until > 0.0:
        current = time.monotonic() if now is None else float(now)
        timeout = min(timeout, max(0.1, status_until - current))
    return timeout


def _probe_pane_meta(pane_id: str) -> Tuple[bool, bool]:
    """``(pane_alive, visible)`` in one tmux call.

    Liveness keeps ``pane_exists`` semantics exactly: tmux 3.8 exits 0 for a
    missing target and prints nothing, so the RESOLVED id is the authority and
    no answer means "not this pane" (a follower must not outlive its pane).
    Visibility is fail-open: a one-off tmux hiccup must never make a live pane
    stop drawing.
    """
    rc, out = tmuxio.run(
        "display-message", "-p", "-t", pane_id,
        "#{pane_id} #{window_active} #{session_attached}",
    )
    if rc != 0 or not out.strip():
        return False, True
    parts = out.strip().split()
    if len(parts) < 3:
        return parts[0] == pane_id, True
    alive = parts[0] == pane_id
    try:
        visible = parts[1] == "1" and int(parts[2]) >= 1
    except ValueError:
        visible = True
    return alive, visible


class FollowActionController:
    """Non-blocking background action dispatcher for ``run_follow``."""

    def __init__(
        self,
        *,
        runner: Optional[tui.BackgroundTaskRunner] = None,
        on_complete: Optional[Callable[[], None]] = None,
        open_tab_fn: Optional[Callable[..., Tuple[bool, str]]] = None,
        transcript_action_fn: Optional[Callable[..., Tuple[bool, str, Optional[Path]]]] = None,
        home: Optional[Path] = None,
        key: Optional[str] = None,
    ) -> None:
        self.runner = runner if runner is not None else tui.BackgroundTaskRunner(
            max_workers=2,
            on_complete=on_complete,
        )
        self._open_tab_fn = open_tab_fn
        self._transcript_action_fn = transcript_action_fn
        self.home = home
        self.key = key

    def submit(
        self,
        act_name: str,
        act_target: Optional[str],
        *,
        now: Optional[float] = None,
    ) -> Tuple[str, bool, float]:
        t = time.monotonic() if now is None else float(now)
        if not act_target:
            return "No worker selected", True, t + 5.0
        if act_name == "tab":
            def _run_tab() -> Tuple[bool, str]:
                if self._open_tab_fn is not None:
                    return self._open_tab_fn(act_target, home=self.home, key=self.key)
                from . import cli as cli_mod
                return cli_mod.open_worker_tab(act_target, home=self.home, key=self.key)

            gen = self.runner.submit("open_tab", _run_tab, kind="read", dedupe=True)
            if gen is None:
                return "Action already in progress", False, t + 2.0
            return "Opening tab...", False, t + 10.0

        def _run_transcript() -> Tuple[bool, str, Optional[Path]]:
            if self._transcript_action_fn is not None:
                return self._transcript_action_fn(act_name, ref=act_target, home=self.home)
            from . import transcript as transcript_mod
            return transcript_mod.run_transcript_action(act_name, ref=act_target, home=self.home)

        gen = self.runner.submit("transcript", _run_transcript, kind="read", dedupe=True)
        if gen is None:
            return "Action already in progress", False, t + 2.0
        busy_msg = {
            "copy": "Copying...",
            "finder": "Opening Finder...",
        }.get(act_name, "Exporting...")
        return busy_msg, False, t + 10.0

    def drain_results(
        self,
        *,
        now: Optional[float] = None,
    ) -> Optional[Tuple[str, bool, float]]:
        results = self.runner.drain()
        if not results:
            return None
        t = time.monotonic() if now is None else float(now)
        latest: Optional[Tuple[str, bool, float]] = None
        for res in results:
            if res.slot == "open_tab":
                if res.ok:
                    ok, msg = res.value
                    latest = (msg, not ok, t + 4.0)
                else:
                    msg = f"Tab failed: {res.error}" if res.error else "Tab failed"
                    latest = (msg, True, t + 5.0)
            elif res.slot == "transcript":
                if res.ok:
                    ok, msg, _exported = res.value
                    latest = (msg, not ok, t + 6.0)
                else:
                    msg = f"Transcript failed: {res.error}" if res.error else "Transcript failed"
                    latest = (msg, True, t + 6.0)
        return latest

    def shutdown(self, timeout_s: float = 0.05) -> None:
        self.runner.shutdown(timeout_s=timeout_s)


def run_follow(home: Optional[Path] = None, key: Optional[str] = None) -> int:
    """Pane-side display loop: redraw when the live root or layout changes."""
    if not enabled():
        print("hermes-tmux: disabled (%s)" % _reason())
        return 0
    pane_id = os.environ.get("TMUX_PANE", "")
    key = key or tmuxio.session_key()
    layout = read_layout(key, home)
    session_label = layout.get("session_name") or tmuxio.current_session_name() or ""

    target = render_path(key, home)
    watcher = WatchSet()
    import signal
    from .transcript import (
        InputParser,
        interactive_tty,
        quiet_tty,
        read_stdin_nonblocking,
    )
    restore = lambda: None
    stdin_fd: Optional[int] = None
    if pane_id:
        try:
            fd = sys.stdin.fileno()
            if os.isatty(fd):
                stdin_fd = fd
        except (OSError, ValueError, AttributeError):
            stdin_fd = None
        restore = interactive_tty(mouse=True) if stdin_fd is not None else quiet_tty()
    if stdin_fd is not None:
        watcher.watch_stdin(stdin_fd)
    # A resized pane is redrawn at its new size at once, not on the next wake.
    watcher.wake_on_signal(signal.SIGWINCH)

    task_r: Optional[int] = None
    task_w: Optional[int] = None
    try:
        task_r, task_w = os.pipe()
        os.set_blocking(task_r, False)
        os.set_blocking(task_w, False)
        watcher.watch_wakeup(task_r)
    except OSError:
        for _fd in (task_r, task_w):
            if _fd is not None:
                try:
                    os.close(_fd)
                except OSError:
                    pass
        task_r = None
        task_w = None

    def _notify_task() -> None:
        if task_w is None:
            return
        try:
            os.write(task_w, b"x")
        except OSError:
            pass

    actions = FollowActionController(on_complete=_notify_task, home=home, key=key)
    probe_cache = _PaneProbeCache(pane_id)
    paths = _PathSetCache()

    def _stop(*_args):
        raise KeyboardInterrupt

    for _sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(_sig, _stop)
        except (OSError, ValueError):
            pass

    parser = InputParser()
    selected_key: Optional[str] = None
    status_message = ""
    status_error = False
    status_until = 0.0
    hit_map: Dict = {}
    last_drawn: Optional[Tuple[str, int, int]] = None
    last_pass_mono = 0.0
    dirty = True                      # first pass always draws
    last_visible = True
    composed_size: Optional[Tuple[int, int]] = None
    try:
        while True:
            now_mono = time.monotonic()
            alive, visible = probe_cache.probe(now_mono)
            if not alive:
                return 0
            if visible and not last_visible:
                self_redraw = True    # reattached: draw again at once
            else:
                self_redraw = False
            last_visible = visible
            if status_message and status_until > 0.0 and now_mono >= status_until:
                status_message = ""
                status_error = False
                status_until = 0.0
                dirty = True              # the status line just changed
            last_pass_mono = now_mono
            size = probe_cache.get_size(now_mono)
            if size != composed_size:
                dirty = True              # resized (or first pass): re-fit
                composed_size = size
            # Paint only when an input actually changed. A timer wake never
            # sets `dirty`, so an idle pane composes nothing at all; that is
            # where the 74.7 ms-per-wake cost went. Surface changes (vnode
            # events, keys, task results, SIGWINCH) always paint, because a
            # reader can be looking at the pane through tmux itself
            # (`capture-pane`, a reattach, an attached client of a grouped
            # session) even when this session reports no attached client.
            if dirty:
                dirty = False
                show_controls = bool(pane_id)
                text = compose_for_pane(
                    home, session_label, pane_id, key, size=size,
                    selected_key=selected_key, controls=show_controls,
                    status_message=status_message, status_error=status_error,
                    hit_map=hit_map,
                )
                order = hit_map.get("worker_order") or []
                if show_controls and order and (selected_key not in order):
                    selected_key = order[0]
                    text = compose_for_pane(
                        home, session_label, pane_id, key, size=size,
                        selected_key=selected_key, controls=show_controls,
                        status_message=status_message, status_error=status_error,
                        hit_map=hit_map,
                    )
                elif show_controls and not order:
                    selected_key = None
                if pane_id and size is not None:
                    frame_sig = (text, size[0], size[1])
                    if frame_sig != last_drawn:
                        _draw(text, pane_id, size=size)
                        last_drawn = frame_sig
            # While the coordinator holds watch.lock, it already watches
            # state.db-wal and rewrites render.txt whenever DB state changes;
            # skipping direct DB watch in follow avoids waking on every parent
            # chat write. If the coordinator dies, follow watches state.db itself.
            coord_up = coordinator_alive(key, home)
            include_db = not coord_up
            if paths.stale(home, include_db=include_db):
                # A delegation appeared/left, or the DB watch toggled: this is
                # the only case that needs the 120-dir walk.
                dirs, files = collect_paths(home, include_db=include_db)
                paths.remember(home, include_db=include_db, dirs=dirs, files=files)
            watcher.sync([target.parent] + paths.dirs, [target] + paths.files)
            timeout = _follow_timeout(bool(hit_map.get("has_live")), visible,
                                      status_until, interactive=stdin_fd is not None)
            fired = watcher.wait(timeout)
            # Anything the wait returned IS the change signal: the render is
            # derived from the files the kqueue covers, so a wake with no event
            # and no input cannot produce a different frame.
            dirty = bool(fired) or watcher.signal_woke or self_redraw
            if watcher.signal_woke:
                last_drawn = None  # SIGWINCH: force immediate redraw at new size
                probe_cache.invalidate_size()
                dirty = True
            if watcher.wakeup_ready:
                _drain_fd(task_r)
            task_update = actions.drain_results()
            if task_update is not None:
                status_message, status_error, status_until = task_update
                dirty = True
            if watcher.stdin_ready and stdin_fd is not None:
                dirty = True          # a key moved the selection or the status line
                raw_in, eof = read_stdin_nonblocking(stdin_fd)
                if eof:
                    watcher.unwatch_stdin()
                    stdin_fd = None
                pending_action: Optional[Tuple[str, Optional[str]]] = None
                for ev in parser.feed(raw_in):
                    kind = ev[0]
                    if kind == "key":
                        k = ev[1]
                        if k in ("j", "down"):
                            selected_key = _step_selection(hit_map.get("worker_order") or [], selected_key, +1)
                            status_message = ""
                            status_error = False
                            status_until = 0.0
                        elif k in ("k", "up"):
                            selected_key = _step_selection(hit_map.get("worker_order") or [], selected_key, -1)
                            status_message = ""
                            status_error = False
                            status_until = 0.0
                        elif k == "enter" and pending_action is None:
                            pending_action = ("tab", selected_key)
                        elif k in ("o", "f", "c") and pending_action is None:
                            pending_action = ({"o": "open", "f": "finder", "c": "copy"}[k], selected_key)
                    elif kind == "wheel":
                        delta = -1 if ev[1] == "up" else +1
                        selected_key = _step_selection(hit_map.get("worker_order") or [], selected_key, delta)
                        status_message = ""
                        status_error = False
                        status_until = 0.0
                    elif kind == "click":
                        col, row = ev[1], ev[2]
                        act = _hit_control(hit_map, col, row)
                        if act is not None:
                            if pending_action is None:
                                pending_action = (act, selected_key)
                        else:
                            clicked_worker = (hit_map.get("row_to_worker") or {}).get(row)
                            if clicked_worker:
                                selected_key = clicked_worker
                                status_message = ""
                                status_error = False
                                status_until = 0.0
                if pending_action is not None:
                    act_name, act_target = pending_action
                    status_message, status_error, status_until = actions.submit(act_name, act_target)
                continue
            if watcher.signal_woke or watcher.wakeup_ready or task_update is not None:
                continue
            if fired:
                if not coord_up:
                    rem = _MIN_RENDER_INTERVAL_S - (time.monotonic() - last_pass_mono)
                    if rem > 0:
                        time.sleep(rem)
                        watcher.wait(0)
                        continue
                watcher.drain(quiet_for=0.05, max_wait=0.25)
    except KeyboardInterrupt:
        return 0
    finally:
        actions.shutdown(timeout_s=0.05)
        watcher.unwatch_wakeup()
        watcher.close()
        for _fd in (task_r, task_w):
            if _fd is not None:
                try:
                    os.close(_fd)
                except OSError:
                    pass
        restore()


def _reason() -> str:
    from .gate import disabled_reason
    return disabled_reason() or "off"
