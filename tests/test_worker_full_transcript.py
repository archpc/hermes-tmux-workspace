"""Regression tests for authoritative untruncated SessionDB worker transcripts."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
