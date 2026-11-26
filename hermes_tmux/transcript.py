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


def run_tail(path: str, follow: bool = True) -> int:
    """Print the transcript at ``path`` readably and keep following it."""
    colour = colour_enabled()
    ascii_mode = labels.ascii_only()
    fmt = Formatter(_pane_width(), colour, ascii_mode)
    style = Style(colour)
    # No cursor and no echo while following: the pane is a view, and a
    # blinking block invites typing. Both are put back on the way out, because
    # this command also runs in a reader's own shell.
    restore = lambda: None
    if colour and follow:
        sys.stdout.write("\033[?25l")
        restore = quiet_tty()
    header_lines = [style("transcript: %s" % labels.defuse(path), DIM)]
    sid = _discover_session_id(path)
    if sid:
        safe_sid = labels.defuse(sid)
        header_lines.append(
            style("session: %s  (full record: hermes sessions export %s)" % (safe_sid, safe_sid), DIM)
        )
    header_lines.append("")
    if not _emit(header_lines):
        return 0

    pane_id = os.environ.get("TMUX_PANE", "")
    # The kernel reports appends, so a new line shows at once; the timeout only
    # bounds the pane-liveness check and the lookahead flush.
    from .watch import WatchSet
    watcher = WatchSet()
    offset = 0
    pending = b""
    ident = None          # (st_dev, st_ino) of the file being followed
    last_pane_check = time.time()
    try:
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
            # Nothing new within one wait: a held line was not a preview.
            if not watcher.wait(_POLL_S) and not _emit(fmt.flush()):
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
        if colour and follow:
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
