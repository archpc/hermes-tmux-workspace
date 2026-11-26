"""Regression tests for authoritative untruncated SessionDB worker transcripts."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pty
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes_tmux import cli, transcript

REPO = Path(__file__).resolve().parent.parent
PY = sys.executable


class _TtyStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class _SessionDbMixin:
    def _setup_home(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hx_full_tx_")
        self.home = Path(self._tmp.name)
        self.db_path = self.home / "state.db"

    def _teardown_home(self) -> None:
        self._tmp.cleanup()

    def _open_writer(self):
        self.assertTrue(transcript._ensure_hermes_agent_importable())
        from persistence.sqlite import SQLiteBackend
        from persistence_assembly import profile_scope

        scope = profile_scope(home=self.home)
        backend = SQLiteBackend({scope.hermes_home_key: self.db_path})
        store = backend.open(scope)
        return backend, store

    def _seed_session(
        self,
        session_id: str,
        *,
        completed: bool = True,
        messages: list[dict] | None = None,
        title: str = "Worker task",
    ) -> None:
        backend, store = self._open_writer()
        from persistence.conversation.messages import NewMessage
        from persistence.conversation.sessions import NewSession
        try:
            store.sessions.create(
                NewSession(
                    session_id=session_id,
                    source="subagent",
                    model="google/gemini-4-hydrogen",
                )
            )
            for msg in messages or []:
                store.messages.append(
                    session_id,
                    NewMessage(
                        role=msg["role"],
                        content=msg["content"],
                        tool_name=msg.get("tool_name"),
                        tool_call_id=msg.get("tool_call_id"),
                        tool_calls=tuple(msg.get("tool_calls") or ()),
                    ),
                )
            if completed:
                store.sessions.end(session_id, "completed")
        finally:
            backend.close()

    def _write_worker(
        self,
        delegation_id: str,
        *,
        task_index: int = 0,
        status: str = "completed",
        session_id: str | None = None,
        goal: str = "Inspect SessionDB transcript",
    ) -> Path:
        ddir = self.home / "cache" / "delegation" / "live" / delegation_id
        ddir.mkdir(parents=True, exist_ok=True)
        log_path = ddir / f"task-{task_index}.log"
        header = [
            "=== Hermes subagent live transcript ===",
            f"delegation: {delegation_id}   task: {task_index}",
            f"goal: {goal}",
            "started: 2026-11-26 10:00:00",
        ]
        if session_id:
            header.append(f"session: {session_id}")
        header.append("========================================")
        header.append("10:00:01  assistant  | short live preview")
        log_path.write_text("\n".join(header) + "\n", encoding="utf-8")

        task = {
            "index": task_index,
            "goal": goal,
            "log": str(log_path),
            "status": status,
        }
        if session_id is not None:
            task["session_id"] = session_id
        manifest = {
            "delegation_id": delegation_id,
            "started": "2026-11-26 10:00:00",
            "task_count": 1,
            "model": "google/gemini-4-hydrogen",
            "tasks": [task],
        }
        if status not in ("running", "active", "in_progress"):
            manifest["completed"] = "2026-11-26 10:05:00"
        (ddir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return log_path


class TestAuthoritativeSessionTranscript(unittest.TestCase, _SessionDbMixin):
    def setUp(self) -> None:
        self._setup_home()

    def tearDown(self) -> None:
        self._teardown_home()

    def test_completed_session_untruncated_payloads_and_zero_scratch_files(self):
        long_assistant = "ASSISTANT_HEAD_" + ("A" * 4500) + "_ASSISTANT_TAIL"
        long_tool = "TOOL_HEAD_" + ("T" * 700) + "_TOOL_TAIL"
        sid = "sess_completed_001"
        self._seed_session(
            sid,
            completed=True,
            messages=[
                {"role": "user", "content": "Run full verification"},
                {
                    "role": "assistant",
                    "content": "Calling tool",
                    "tool_calls": [{"id": "tc1", "function": {"name": "terminal", "arguments": "{}"}}],
                },
                {
                    "role": "tool",
                    "tool_name": "terminal",
                    "tool_call_id": "tc1",
                    "content": long_tool,
                },
                {"role": "assistant", "content": long_assistant},
            ],
        )
        self._write_worker("deleg_aaabbb01", status="completed", session_id=sid)

        env = {
            **os.environ,
            "HERMES_HOME": str(self.home),
            "TMPDIR": str(self.home / "tmp"),
        }
        (self.home / "tmp").mkdir(exist_ok=True)
        (self.home / "config.yaml").write_text("model: google/gemini-4-hydrogen\n", encoding="utf-8")

        for argv in (
            ["transcript", "aaabbb01#0"],
            ["open", "aaabbb01#0", "--full"],
        ):
            with self.subTest(argv=argv):
                proc = subprocess.run(
                    [PY, "-m", "hermes_tmux", *argv],
                    cwd=str(REPO),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(long_assistant, proc.stdout)
                self.assertIn(long_tool, proc.stdout)
                self.assertNotIn("(+", proc.stdout)
                self.assertFalse((self.home / "session-exports").exists())
                self.assertEqual(list((self.home / "tmp").iterdir()), [])

    def test_active_session_wal_readonly_does_not_lock_writer_and_notes_running(self):
        sid = "sess_active_002"
        self._seed_session(
            sid,
            completed=False,
            messages=[
                {"role": "user", "content": "Start long task"},
                {"role": "assistant", "content": "Committed turn 1"},
            ],
        )
        self._write_worker("deleg_active02", status="running", session_id=sid)

        # Keep an open writer connection in WAL mode while reading.
        from persistence.conversation.messages import NewMessage

        backend, store = self._open_writer()
        try:
            con = sqlite3.connect(str(self.db_path), timeout=0.5)
            try:
                mode = con.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
            finally:
                con.close()

            with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = cli.main(["transcript", "active02#0", "--no-pager"])

            self.assertEqual(rc, 0, err_buf.getvalue())
            out = out_buf.getvalue()
            self.assertIn("Committed turn 1", out)
            self.assertIn("still running", out)

            # Writer must not be locked out after/during our read-only open.
            store.messages.append(
                sid,
                NewMessage(role="assistant", content="Committed turn 2 after read"),
            )
        finally:
            backend.close()

        # Subsequent read sees the newly committed message.
        md, err = transcript.export_session_markdown(sid, home=self.home)
        self.assertIsNone(err)
        assert md is not None
        self.assertIn("Committed turn 2 after read", md)

    def test_missing_session_id_and_pruned_session_diagnostics(self):
        self._write_worker("deleg_nosid003", status="failed", session_id=None)
        self._write_worker("deleg_pruned04", status="completed", session_id="sess_pruned_404")
        # Create an empty state.db with schema so SessionDB exists, without sess_pruned_404.
        self._seed_session("sess_other_999", completed=True)

        env = {**os.environ, "HERMES_HOME": str(self.home)}

        # 1. Missing session_id on worker
        proc_missing = subprocess.run(
            [PY, "-m", "hermes_tmux", "transcript", "nosid003#0"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc_missing.returncode, 0)
        self.assertIn("no recorded session_id", proc_missing.stderr)
        self.assertNotIn("Traceback", proc_missing.stderr)

        # 2. Pruned / absent session in SessionDB
        proc_pruned = subprocess.run(
            [PY, "-m", "hermes_tmux", "open", "pruned04#0", "--full"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc_pruned.returncode, 0)
        self.assertIn("not found in SessionDB", proc_pruned.stderr)
        self.assertNotIn("Traceback", proc_pruned.stderr)

        # 3. Unknown ref altogether
        proc_unknown = subprocess.run(
            [PY, "-m", "hermes_tmux", "transcript", "doesnotexist99"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc_unknown.returncode, 0)
        self.assertIn("no worker or session matches", proc_unknown.stderr)
        self.assertNotIn("Traceback", proc_unknown.stderr)

    def test_tty_defuses_escape_sequences_and_pipes_to_pager(self):
        hostile = (
            "before\x1b]52;c;cHduZWQ=\x07middle"
            "\x1b[2J\x1b[H\r\x00\u202eRTL\u202cafter\tkeep\nline2"
        )
        tty_buf = _TtyStringIO()
        rc = transcript.emit_transcript_output(hostile, no_pager=True, stream=tty_buf)
        self.assertEqual(rc, 0)
        rendered = tty_buf.getvalue()
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\x00", rendered)
        self.assertNotIn("\r", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertIn("before", rendered)
        self.assertIn("after\tkeep\nline2", rendered)

        # Pager path when stdout.isatty() is True and PAGER is configured.
        fake_proc = mock.MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate.return_value = (None, None)
        with (
            mock.patch.object(sys.stdout, "isatty", return_value=True),
            mock.patch.dict(os.environ, {"PAGER": "less -R"}),
            mock.patch("hermes_tmux.transcript.shutil.which", return_value="/usr/bin/less"),
            mock.patch("hermes_tmux.transcript.subprocess.Popen", return_value=fake_proc) as popen_mock,
        ):
            rc_pager = transcript.emit_transcript_output("hello\x1b]52;c;x\x07\n", no_pager=False)
        self.assertEqual(rc_pager, 0)
        popen_mock.assert_called_once_with(["less", "-R"], stdin=subprocess.PIPE, text=True)
        sent = fake_proc.communicate.call_args.kwargs["input"]
        self.assertNotIn("\x1b", sent)
        self.assertIn("hello", sent)

    def test_tty_unterminated_osc_does_not_swallow_subsequent_lines(self):
        hostile = "before\x1b]52;c;unterminated\nline2\nline3"
        tty_buf = _TtyStringIO()
        rc = transcript.emit_transcript_output(hostile, no_pager=True, stream=tty_buf)
        self.assertEqual(rc, 0)
        rendered = tty_buf.getvalue()
        self.assertNotIn("\x1b", rendered)
        self.assertEqual(rendered, "before \nline2\nline3\n")

        hostile_dcs = "dcs_prefix\x1bP1$qunterminated\nline2\n"
        tty_buf_dcs = _TtyStringIO()
        rc_dcs = transcript.emit_transcript_output(hostile_dcs, no_pager=True, stream=tty_buf_dcs)
        self.assertEqual(rc_dcs, 0)
        rendered_dcs = tty_buf_dcs.getvalue()
        self.assertNotIn("\x1b", rendered_dcs)
        self.assertEqual(rendered_dcs, "dcs_prefix \nline2\n")

    def test_cli_parser_preserves_default_open_and_supports_full_and_transcript(self):
        parser = cli.build_parser()
        args_default = parser.parse_args(["open", "abc12345#0"])
        self.assertFalse(args_default.full)
        self.assertIs(args_default.func, cli.cmd_open)

        args_full = parser.parse_args(["open", "abc12345#0", "--full", "--no-pager"])
        self.assertTrue(args_full.full)
        self.assertTrue(args_full.no_pager)
        self.assertIs(args_full.func, cli.cmd_open)

        args_tx = parser.parse_args(["transcript", "abc12345#0", "--no-pager"])
        self.assertEqual(args_tx.ref, "abc12345#0")
        self.assertTrue(args_tx.no_pager)
        self.assertIs(args_tx.func, cli.cmd_transcript)

    def test_active_background_worker_resolves_session_event_line(self):
        sid = "20261126_090000_act001"
        self._seed_session(
            sid,
            completed=False,
            messages=[
                {"role": "user", "content": "Investigate active worker"},
                {"role": "assistant", "content": "Active session event turn"},
            ],
        )
        # Real LiveTranscriptWriter.record_session_id() writes an event line, not a header line,
        # and manifest.json may not carry session_id yet.
        live_dir = self.home / "cache" / "delegation" / "live" / "deleg_evtses01"
        live_dir.mkdir(parents=True, exist_ok=True)
        log_path = live_dir / "task-0.log"
        log_path.write_text(
            "=== Hermes subagent live transcript ===\n"
            "delegation: deleg_evtses01   task: 0\n"
            "goal: Active worker\n"
            "started: 2026-11-26 09:00:00\n"
            "========================================\n"
            "09:00:00 user     | kickoff: Investigate active worker\n"
            f"09:00:00 session  | {sid}\n"
            "09:00:01 start    | Investigate active worker\n",
            encoding="utf-8",
        )
        (live_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "delegation_id": "deleg_evtses01",
                    "started": "2026-11-26 09:00:00",
                    "task_count": 1,
                    "tasks": [{"index": 0, "goal": "Active worker", "log": str(log_path), "status": "running"}],
                }
            ),
            encoding="utf-8",
        )

        env = {**os.environ, "HERMES_HOME": str(self.home)}
        proc = subprocess.run(
            [PY, "-m", "hermes_tmux", "open", "evtses01#0", "--full", "--no-pager"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Active session event turn", proc.stdout)
        self.assertIn("still running", proc.stdout)

    def test_completed_background_worker_resolves_via_subagent_id_without_guessing(self):
        parent_sid = "local-parent-001"
        sid = "20261126_090100_sub002"
        self._seed_session(
            sid,
            completed=True,
            messages=[
                {"role": "user", "content": "Run subagent task"},
                {"role": "assistant", "content": "Resolved via subagent_id join"},
            ],
        )
        # Stamp parent_session_id + _subagent_id onto the child session and seed async_delegations
        con = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            con.execute(
                "UPDATE sessions SET parent_session_id = ?, model_config = ? WHERE id = ?",
                (parent_sid, json.dumps({"_delegate_from": parent_sid, "_subagent_id": "sa-1-join02"}), sid),
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS async_delegations ("
                "delegation_id TEXT PRIMARY KEY, parent_session_id TEXT, state TEXT, "
                "dispatched_at REAL, completed_at REAL, task_json TEXT, result_json TEXT)"
            )
            con.execute(
                "INSERT INTO async_delegations "
                "(delegation_id, origin_session, parent_session_id, state, dispatched_at, completed_at, updated_at, task_json, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "deleg_dbjoin02",
                    parent_sid,
                    parent_sid,
                    "completed",
                    1795700000.0,
                    1795700010.0,
                    1795700010.0,
                    json.dumps({"is_batch": True}),
                    json.dumps({"results": [{"task_index": 1, "status": "completed", "subagent_id": "sa-1-join02"}]}),
                ),
            )
            con.commit()
        finally:
            con.close()

        # Manifest and log both omit session_id (pre-7c709e13c9c gateway behavior).
        live_dir = self.home / "cache" / "delegation" / "live" / "deleg_dbjoin02"
        live_dir.mkdir(parents=True, exist_ok=True)
        log_path = live_dir / "task-1.log"
        log_path.write_text(
            "=== Hermes subagent live transcript ===\n"
            "delegation: deleg_dbjoin02   task: 1\n"
            "started: 2026-11-26 09:01:00\n"
            "========================================\n",
            encoding="utf-8",
        )
        (live_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "delegation_id": "deleg_dbjoin02",
                    "started": "2026-11-26 09:01:00",
                    "task_count": 2,
                    "tasks": [{"index": 1, "goal": "Task 1", "log": str(log_path), "status": "completed"}],
                }
            ),
            encoding="utf-8",
        )

        env = {**os.environ, "HERMES_HOME": str(self.home)}
        proc = subprocess.run(
            [PY, "-m", "hermes_tmux", "open", "dbjoin02#1", "--full", "--no-pager"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Resolved via subagent_id join", proc.stdout)

        # Ambiguous subagent_id (two sessions with same parent_session_id + _subagent_id) must NOT guess.
        sid_dup = "20261126_090100_sub002_dup"
        self._seed_session(sid_dup, completed=True, messages=[{"role": "user", "content": "dup"}])
        con = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            con.execute(
                "UPDATE sessions SET parent_session_id = ?, model_config = ? WHERE id = ?",
                (parent_sid, json.dumps({"_delegate_from": parent_sid, "_subagent_id": "sa-1-join02"}), sid_dup),
            )
            con.commit()
        finally:
            con.close()

        proc_amb = subprocess.run(
            [PY, "-m", "hermes_tmux", "open", "dbjoin02#1", "--full", "--no-pager"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc_amb.returncode, 0)
        self.assertIn("no recorded session_id", proc_amb.stderr)

    def test_resolve_hermes_runtime_prefers_store_launcher_and_rejects_bare_path_python(self):
        with tempfile.TemporaryDirectory(prefix="hx_rt_probe_") as td:
            root = Path(td)
            fake_store_py = root / "store_python3"
            fake_store_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_store_py.chmod(0o755)

            launcher = root / ".hermes" / "bin" / "hermes"
            launcher.parent.mkdir(parents=True, exist_ok=True)
            launcher.write_text(
                f'#!/bin/sh\nprintf \'["{fake_store_py}", "-I", "-c", "pass"]\\n\'\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            # Even if a legacy venv exists, the authoritative store launcher wins.
            legacy_py = root / "venv" / "bin" / "python"
            legacy_py.parent.mkdir(parents=True, exist_ok=True)
            legacy_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            legacy_py.chmod(0o755)

            self.assertEqual(
                transcript._resolve_hermes_runtime(root),
                ("store_bootstrap", str(fake_store_py)),
            )

            # Without a store launcher, checkout-local .venv/venv is used as fallback.
            launcher.unlink()
            with mock.patch("hermes_tmux.transcript.shutil.which", return_value=None):
                self.assertEqual(
                    transcript._resolve_hermes_runtime(root),
                    ("venv", str(legacy_py)),
                )

            # Without launcher OR checkout venv, never pick an arbitrary bare python3.x from PATH.
            legacy_py.unlink()
            with mock.patch(
                "hermes_tmux.transcript.shutil.which",
                side_effect=lambda name: None if name == "hermes" else "/opt/homebrew/bin/python3.14",
            ):
                self.assertIsNone(transcript._resolve_hermes_runtime(root))

    def test_missing_runtime_dependency_in_process_triggers_hermes_runtime_delegation(self):
        sid = "20261126_091000_dep001"
        self._seed_session(sid, completed=True, messages=[{"role": "user", "content": "hi"}])

        # Simulate Homebrew Python 3.15: top-level hermes-agent imports succeed,
        # but _open_readonly_store raises ModuleNotFoundError("No module named 'ruamel'").
        with (
            mock.patch.object(transcript, "_ensure_hermes_agent_importable", return_value=True),
            mock.patch.object(
                transcript,
                "_open_readonly_store",
                side_effect=ModuleNotFoundError("No module named 'ruamel'"),
            ),
            mock.patch.object(transcript, "_find_hermes_agent_root", return_value=Path("/fake/agent")),
            mock.patch.object(
                transcript,
                "_resolve_hermes_runtime",
                return_value=("store_bootstrap", "/fake/store/python3"),
            ),
            mock.patch.object(
                transcript,
                "_export_via_hermes_runtime",
                return_value=("# Delegated Markdown", None),
            ) as delegate_mock,
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("_HERMES_TMUX_EXPORT_SUBPROC", None)
            md, err = transcript.export_session_markdown(sid, home=self.home)

        self.assertIsNone(err)
        self.assertEqual(md, "# Delegated Markdown")
        delegate_mock.assert_called_once()

        # Non-dependency errors (e.g. sqlite3.DatabaseError) must NOT trigger delegation.
        with (
            mock.patch.object(transcript, "_ensure_hermes_agent_importable", return_value=True),
            mock.patch.object(
                transcript,
                "_open_readonly_store",
                side_effect=sqlite3.DatabaseError("file is not a database"),
            ),
            mock.patch.object(transcript, "_export_via_hermes_runtime") as no_delegate_mock,
        ):
            md_err, err_msg = transcript.export_session_markdown(sid, home=self.home)

        self.assertIsNone(md_err)
        self.assertIn("file is not a database", err_msg or "")
        no_delegate_mock.assert_not_called()

        # Inside the delegated subprocess (_HERMES_TMUX_EXPORT_SUBPROC=1), never recurse.
        with (
            mock.patch.object(transcript, "_ensure_hermes_agent_importable", return_value=True),
            mock.patch.object(
                transcript,
                "_open_readonly_store",
                side_effect=ModuleNotFoundError("No module named 'ruamel'"),
            ),
            mock.patch.object(transcript, "_export_via_hermes_runtime") as no_recurse_mock,
            mock.patch.dict(os.environ, {"_HERMES_TMUX_EXPORT_SUBPROC": "1"}),
        ):
            md_sub, err_sub = transcript.export_session_markdown(sid, home=self.home)

        self.assertIsNone(md_sub)
        self.assertIn("No module named 'ruamel'", err_sub or "")
        no_recurse_mock.assert_not_called()

    def test_clean_shell_invocation_without_agent_env_no_pager_and_pager(self):
        # Verify the actual launcher script works when invoked with a stripped
        # environment (no PYTHONPATH, no VIRTUAL_ENV, no Hermes venv on PATH)
        # under a bare system/Homebrew python3 lacking ruamel.
        if transcript._resolve_hermes_runtime(transcript._find_hermes_agent_root()) is None:
            self.skipTest("Hermes runtime not installed on this host")

        sid = "20261126_092000_clean01"
        marker = "CLEAN_SHELL_AUTHORITATIVE_BODY_92000"
        self._seed_session(
            sid,
            completed=True,
            messages=[
                {"role": "user", "content": "Verify clean shell execution"},
                {"role": "assistant", "content": marker},
            ],
        )
        self._write_worker("deleg_clean001", status="completed", session_id=sid)

        # Build a clean PATH with standard user/Homebrew/system bins only (no Hermes venv/tools).
        clean_path_parts = [
            p
            for p in (
                str(Path.home() / ".local" / "bin"),
                "/opt/homebrew/bin",
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
            )
            if os.path.isdir(p)
        ]
        clean_env = {
            "HOME": str(Path.home()),
            "USER": os.environ.get("USER", "user"),
            "PATH": os.pathsep.join(clean_path_parts),
            "TERM": "xterm-256color",
            "HERMES_HOME": str(self.home),
        }
        launcher = str(REPO / "hermes-tmux")

        # 1. --no-pager path (non-TTY pipe)
        proc = subprocess.run(
            [launcher, "open", "clean001#0", "--full", "--no-pager"],
            cwd=str(Path.home()),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(marker, proc.stdout)
        self.assertNotIn("No module named", proc.stderr)

        # 2. Pager path on a real PTY (PAGER=cat exercises the TTY pager branch end-to-end)
        master, slave = pty.openpty()
        try:
            pager_env = {**clean_env, "PAGER": "cat"}
            p_proc = subprocess.Popen(
                [launcher, "open", "clean001#0", "--full"],
                cwd=str(Path.home()),
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=pager_env,
                close_fds=True,
            )
            os.close(slave)
            slave = -1
            chunks = []
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                r, _, _ = select.select([master], [], [], 0.2)
                if r:
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                elif p_proc.poll() is not None:
                    break
            rc = p_proc.wait(timeout=10)
            pty_out = b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            if slave >= 0:
                os.close(slave)
            os.close(master)

        self.assertEqual(rc, 0, pty_out)
        self.assertIn(marker, pty_out)
        self.assertNotIn("No module named", pty_out)


if __name__ == "__main__":
    unittest.main()
