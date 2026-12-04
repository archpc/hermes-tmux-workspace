"""Deterministic regression tests for hx:processes state consistency, identity, and rendering."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes_tmux import processes, tui


def _proc(
    proc_id: str,
    *,
    pid: int = 1000,
    create_time: float = 1700000000.0,
    subsystem: str = "gateway",
    alive: bool = True,
    health: str = "healthy",
    orphan: bool = False,
    stale: bool = False,
    command: str = "hermes",
) -> dict:
    return {
        "id": proc_id,
        "pid": pid,
        "ppid": 1,
        "pgid": pid,
        "create_time": create_time,
        "host": "test.local",
        "hermes_home": "/tmp/h",
        "subsystem": subsystem,
        "lifecycle_policy": "supervised",
        "ownership_mode": "shared",
        "alive": alive,
        "orphan": orphan,
        "stale": stale,
        "health": health,
        "command": command,
    }


def _snap(procs: list[dict], *, fallback: bool = False) -> dict:
    d = {
        "generated_at": 1700000010.0,
        "host": "test.local",
        "hermes_home": "/tmp/h",
        "summary": processes.compute_summary(procs),
        "processes": procs,
    }
    if fallback:
        d["fallback"] = True
    return d


class TestFrameInvalidationAndResize(unittest.TestCase):
    def test_frame_differ_erases_eol_and_clears_on_resize_or_invalidate(self) -> None:
        differ = tui.FrameDiffer()
        buf = io.StringIO()

        # Initial render with clear_screen=False uses \033[H + \033[K per line + \033[J
        self.assertTrue(differ.render("line1-long\nline2", 80, 2, stream=buf, clear_screen=False))
        out1 = buf.getvalue()
        self.assertTrue(out1.startswith("\033[H"))
        self.assertNotIn("\033[2J", out1)
        self.assertIn("line1-long\033[K\nline2\033[K", out1)
        self.assertTrue(out1.endswith("\033[J"))

        # Identical frame writes 0 bytes (idle quiescence)
        pos = len(buf.getvalue())
        self.assertFalse(differ.render("line1-long\nline2", 80, 2, stream=buf, clear_screen=False))
        self.assertEqual(len(buf.getvalue()), pos)

        # Size change triggers \033[H\033[2J even with clear_screen=False
        self.assertTrue(differ.render("line1\nline2", 60, 2, stream=buf, clear_screen=False))
        out2 = buf.getvalue()[pos:]
        self.assertTrue(out2.startswith("\033[H\033[2J"))
        self.assertIn("line1\033[K\nline2\033[K", out2)

        # Explicit invalidate triggers \033[H\033[2J on next render
        pos2 = len(buf.getvalue())
        differ.invalidate()
        self.assertTrue(differ.render("line1\nline2", 60, 2, stream=buf, clear_screen=False))
        out3 = buf.getvalue()[pos2:]
        self.assertTrue(out3.startswith("\033[H\033[2J"))

    def test_narrow_width_below_20_does_not_wrap(self) -> None:
        snap = _snap([_proc("gw-very-long-id", pid=101)])
        rendered = processes.render_processes(snap, width=14, height=8, controls=True, colour=False)
        lines = rendered.split("\n")
        self.assertEqual(len(lines), 8)
        for ln in lines:
            self.assertLessEqual(tui.visible_width(ln), 14)

    def test_terminal_session_unwatches_stdin_on_eof(self) -> None:
        r_fd, w_fd = os.pipe()
        os.close(w_fd)
        try:
            sess = tui.TerminalSession(stdin=io.StringIO(""), stdout=io.StringIO())
            sess._stdin_fd = r_fd
            data, resized, eof, woken = sess.wait_event(0.05)
            self.assertEqual(data, b"")
            self.assertTrue(eof)
            self.assertIsNone(sess._stdin_fd)
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass


class TestDeduplicationAndSnapshotConsistency(unittest.TestCase):
    def test_fallback_deduplicates_across_ledgers_by_pid_and_incarnation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hh = Path(tmp)
            (hh / "processes.json").write_text(json.dumps([
                {"id": "gw:1001", "pid": 1001, "create_time": 100.0, "subsystem": "gateway", "alive": True, "health": "healthy"},
                {"id": "ledger:2002", "pid": 2002, "create_time": 150.0, "subsystem": "cli", "alive": False, "health": "exited"},
            ]))
            (hh / "gateway_state.json").write_text(json.dumps({
                "pid": 1001, "create_time": 100.0, "status": "running", "command": "hermes gateway",
            }))
            (hh / "spawn-ledger.json").write_text(json.dumps([
                {"id": "pid-1001", "pid": 1001, "create_time": 100.0, "alive": True},
                # Different incarnation (PID reuse): must NOT be merged with pid 2002 ct=150.0
                {"id": "ledger:2002-new", "pid": 2002, "create_time": 300.0, "subsystem": "cli", "alive": True, "health": "healthy"},
            ]))

            snap = processes.collect_processes(hh, runner=lambda *a, **kw: (1, "", "no hermes"))
            self.assertTrue(snap.get("fallback"))
            ids = [p["id"] for p in snap["processes"]]
            self.assertEqual(ids, ["gw:1001", "ledger:2002", "ledger:2002-new"])
            self.assertEqual(snap["processes"][0]["command"], "hermes gateway")
            self.assertEqual(snap["summary"]["total"], 3)
            self.assertEqual(snap["summary"]["alive"], 2)
            self.assertEqual(snap["summary"]["exited"], 1)

    def test_collect_processes_deduplicates_and_recomputes_mismatched_summary(self) -> None:
        raw_payload = {
            "host": "fixture.example",
            "summary": {"total": 99, "alive": 99, "exited": 0, "orphans": 0, "stale": 0, "unhealthy": 0, "release_drift": 0},
            "processes": [
                _proc("gw:100", pid=100, create_time=10.0, alive=False, health="exited"),
                _proc("gw:100", pid=100, create_time=10.0, alive=True, health="healthy", command="gw"),
                _proc("mcp:rea:200", pid=200, create_time=20.0, subsystem="mcp", alive=True, health="healthy"),
            ],
        }
        snap = processes.collect_processes(
            runner=lambda *a, **kw: (0, json.dumps(raw_payload), ""),
            hermes_bin="hermes",
        )
        self.assertEqual(len(snap["processes"]), 2)
        self.assertEqual(snap["summary"]["total"], 2)
        self.assertEqual(snap["summary"]["alive"], 2)
        self.assertTrue(snap["processes"][0]["alive"])


class TestStableSelectionAndActionTargeting(unittest.TestCase):
    def test_selection_tracks_identity_across_inventory_churn_and_targets_correctly(self) -> None:
        invoked = []
        p_alpha = _proc("proc-alpha", pid=1001, create_time=10.0, subsystem="gateway")
        p_beta = _proc("proc-beta", pid=1002, create_time=20.0, subsystem="mcp")
        p_gamma = _proc("proc-gamma", pid=1003, create_time=30.0, subsystem="cli")
        current_snap = _snap([p_alpha, p_beta, p_gamma])

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            if argv[1:3] == ["ps", "--json"]:
                return (0, json.dumps(current_snap), "")
            if argv[1] in ("stop", "restart"):
                return (0, f"{argv[1]} {argv[2]}", "")
            return (1, "", "unexpected")

        ctrl = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes")
        ctrl.refresh()
        ctrl.handle_key("j")  # select proc-beta at idx 1
        self.assertEqual(ctrl.selected_process()["id"], "proc-beta")

        # Churn: proc-alpha exits/disappears -> proc-beta shifts to idx 0
        current_snap = _snap([p_beta, p_gamma])
        ctrl.refresh()
        self.assertEqual(ctrl.selected_idx, 0)
        self.assertEqual(ctrl.selected_process()["id"], "proc-beta")

        # Stop must target proc-beta, NOT proc-gamma
        ctrl.handle_key("s")
        self.assertIsNotNone(ctrl.pending_confirm)
        self.assertEqual(ctrl.pending_confirm[1], "proc-beta")
        ctrl.handle_key("y")
        self.assertIn(["hermes", "stop", "proc-beta"], invoked)
        self.assertNotIn(["hermes", "stop", "proc-gamma"], invoked)

    def test_pending_confirm_invalidated_when_target_vanishes_or_changes_incarnation(self) -> None:
        invoked = []
        p_beta = _proc("proc-beta", pid=1002, create_time=20.0)
        p_beta_reused = _proc("proc-beta", pid=9999, create_time=99.0)
        snap1 = _snap([_proc("proc-alpha", pid=1001, create_time=10.0), p_beta])

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            return (0, "ok", "")

        ctrl = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes")
        ctrl._apply_snapshot(snap1)
        ctrl.handle_key("j")
        ctrl.handle_key("s")
        self.assertIsNotNone(ctrl.pending_confirm)

        # In-flight refresh returns reused PID for same ID -> confirm must be cancelled!
        ctrl._apply_snapshot(_snap([p_beta_reused]))
        self.assertIsNone(ctrl.pending_confirm)
        self.assertTrue(ctrl.status_error)
        ctrl.handle_key("y")
        self.assertEqual(invoked, [])

        # Repeat for vanished target
        ctrl._apply_snapshot(snap1)
        ctrl.handle_key("j")
        ctrl.handle_key("R")
        self.assertIsNotNone(ctrl.pending_confirm)
        ctrl._apply_snapshot(_snap([_proc("proc-alpha", pid=1001, create_time=10.0)]))
        self.assertIsNone(ctrl.pending_confirm)
        self.assertTrue(ctrl.status_error)
        ctrl.handle_key("y")
        self.assertEqual(invoked, [])

    def test_unsafe_actions_disabled_on_fallback_synthetic_or_ambiguous_ids(self) -> None:
        invoked = []
        ctrl = processes.ProcessesController(
            runner=lambda argv, **kw: (invoked.append(list(argv)), (0, "ok", ""))[1],
            hermes_bin="hermes",
        )

        # 1. Fallback snapshot disables s, R, x
        ctrl._apply_snapshot(_snap([_proc("gw:1", pid=1)], fallback=True))
        for key in ("s", "R", "x"):
            ctrl.handle_key(key)
            self.assertIsNone(ctrl.pending_confirm)
            self.assertTrue(ctrl.status_error)
        self.assertEqual(invoked, [])

        # 2. Synthetic ID disables s, R
        ctrl._apply_snapshot(_snap([_proc("pid-1234", pid=1234)]))
        for key in ("s", "R"):
            ctrl.handle_key(key)
            self.assertIsNone(ctrl.pending_confirm)
            self.assertTrue(ctrl.status_error)
        self.assertEqual(invoked, [])

        # 3. Ambiguous duplicate ID disables s, R
        ctrl._apply_snapshot(_snap([_proc("dup-1", pid=10), _proc("dup-1", pid=11)]))
        for key in ("s", "R"):
            ctrl.handle_key(key)
            self.assertIsNone(ctrl.pending_confirm)
            self.assertTrue(ctrl.status_error)
        self.assertEqual(invoked, [])

    def test_stale_reap_preview_rejected_on_inventory_churn(self) -> None:
        invoked = []
        gate = threading.Event()
        snap1 = _snap([_proc("orp-1", pid=101, orphan=True)])
        snap2 = _snap([_proc("orp-1", pid=101, orphan=True), _proc("orp-2", pid=102, orphan=True)])

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            if argv[1] == "reap" and "--apply" not in argv:
                gate.wait(timeout=2.0)
                return (0, "would reap 1", "")
            return (0, "reaped", "")

        tr = tui.BackgroundTaskRunner(max_workers=2)
        try:
            ctrl = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes", task_runner=tr)
            ctrl._apply_snapshot(snap1)
            ctrl.handle_key("x")
            # Inventory changes before reap-preview returns
            ctrl._apply_snapshot(snap2)
            gate.set()
            deadline = time.monotonic() + 2.0
            while tr.in_flight("reap-preview") and time.monotonic() < deadline:
                time.sleep(0.01)
            ctrl.poll_tasks()
            self.assertIsNone(ctrl.pending_confirm)
            self.assertTrue(ctrl.status_error)
            self.assertNotIn(["hermes", "reap", "--apply"], invoked)
        finally:
            gate.set()
            tr.shutdown(timeout_s=0.2)

    def test_identical_refresh_does_not_invalidate_reap_preview(self) -> None:
        invoked = []
        gate = threading.Event()
        snap1 = _snap([_proc("orp-1", pid=101, orphan=True)])
        snap1_copy = _snap([_proc("orp-1", pid=101, orphan=True)])
        snap1_copy["generated_at"] = 1700000999.0

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            if argv[1] == "reap" and "--apply" not in argv:
                gate.wait(timeout=2.0)
                return (0, "would reap 1", "")
            return (0, "reaped", "")

        tr = tui.BackgroundTaskRunner(max_workers=2)
        try:
            ctrl = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes", task_runner=tr)
            ctrl._apply_snapshot(snap1)
            ctrl.handle_key("x")
            # Identical inventory refresh while reap-preview is in flight must NOT invalidate preview
            ctrl._apply_snapshot(snap1_copy)
            gate.set()
            deadline = time.monotonic() + 2.0
            while tr.in_flight("reap-preview") and time.monotonic() < deadline:
                time.sleep(0.01)
            ctrl.poll_tasks()
            self.assertIsNotNone(ctrl.pending_confirm)
            self.assertEqual(ctrl.pending_confirm[0], "reap")
            self.assertFalse(ctrl.status_error)

            # Identical inventory refresh while pending_confirm is open must NOT cancel confirm
            ctrl._apply_snapshot(snap1_copy)
            self.assertIsNotNone(ctrl.pending_confirm)
            ctrl.handle_key("y")
            deadline = time.monotonic() + 2.0
            while tr.mutation_in_flight() and time.monotonic() < deadline:
                time.sleep(0.01)
            ctrl.poll_tasks()
            self.assertIn(["hermes", "reap", "--apply"], invoked)
        finally:
            gate.set()
            tr.shutdown(timeout_s=0.2)

    def test_executor_side_identity_validation_and_pid_reuse_without_create_time(self) -> None:
        invoked = []

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            return (0, "ok", "")

        # 1. Direct run_hermes_action rejects synthetic/empty/fallback/ambiguous/incarnation mismatch
        for bad_id in ("", "   ", "unknown", "pid-1234", "gateway"):
            ok, msg = processes.run_hermes_action("stop", bad_id, runner=runner_fn, hermes_bin="hermes")
            self.assertFalse(ok)
            self.assertIn("unsafe or missing", msg)

        ok_fb, msg_fb = processes.run_hermes_action(
            "stop", "gw-1", snapshot=_snap([_proc("gw-1", pid=10)], fallback=True), runner=runner_fn, hermes_bin="hermes"
        )
        self.assertFalse(ok_fb)
        self.assertIn("fallback", msg_fb)

        ok_amb, msg_amb = processes.run_hermes_action(
            "restart", "dup-1", snapshot=_snap([_proc("dup-1", pid=10), _proc("dup-1", pid=11)]), runner=runner_fn, hermes_bin="hermes"
        )
        self.assertFalse(ok_amb)
        self.assertIn("Ambiguous", msg_amb)

        # 2. PID reuse when create_time is missing (None): command or subsystem change rejects
        p_no_ct = _proc("wrk-1", pid=500, subsystem="cli", command="hermes chat")
        p_no_ct["create_time"] = None
        p_reused_cmd = _proc("wrk-1", pid=500, subsystem="cli", command="python3 other_worker.py")
        p_reused_cmd["create_time"] = None

        ok_inc, msg_inc = processes.run_hermes_action(
            "stop",
            "wrk-1",
            snapshot=_snap([p_reused_cmd]),
            expected_identity=p_no_ct,
            runner=runner_fn,
            hermes_bin="hermes",
        )
        self.assertFalse(ok_inc)
        self.assertIn("incarnation mismatch", msg_inc)
        self.assertEqual(invoked, [])

        # Controller confirm also rejects PID reuse without create_time
        ctrl = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes")
        ctrl._apply_snapshot(_snap([p_no_ct]))
        ctrl.handle_key("s")
        self.assertIsNotNone(ctrl.pending_confirm)
        ctrl._apply_snapshot(_snap([p_reused_cmd]))
        self.assertIsNone(ctrl.pending_confirm)
        self.assertTrue(ctrl.status_error)
        ctrl.handle_key("y")
        self.assertEqual(invoked, [])

    def test_inspect_allowed_on_fallback_synthetic_id_and_filter_does_not_emit_exited_notice(self) -> None:
        invoked = []

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            if argv[1] == "inspect":
                return (0, f"detail for {argv[2]}", "")
            return (0, "ok", "")

        # 1. Read-only inspect works on synthetic pid-* ID even in fallback mode
        fb_snap = _snap([_proc("pid-4242", pid=4242)], fallback=True)
        ctrl = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes")
        ctrl._apply_snapshot(fb_snap)
        ctrl.handle_key("i")
        self.assertIn(["hermes", "inspect", "pid-4242"], invoked)
        self.assertEqual(ctrl.inspect_text, "detail for pid-4242")
        self.assertFalse(ctrl.status_error)

        # 2. Filtering out selected alive process does NOT emit false "exited/removed" notice
        p1 = _proc("gw-beta", pid=101, alive=True)
        p2 = _proc("gw-gamma", pid=102, alive=True)
        ctrl2 = processes.ProcessesController(runner=runner_fn, hermes_bin="hermes")
        ctrl2._apply_snapshot(_snap([p1, p2]))
        self.assertEqual(ctrl2.selected_process()["id"], "gw-beta")
        ctrl2.handle_key("/")
        for ch in "gamma":
            ctrl2.handle_key(ch)
        ctrl2.handle_key("esc")
        self.assertNotIn("exited/removed", ctrl2.status_message)

    def test_prefer_local_deduplicates_and_gates_synthetic_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hh = Path(tmp)
            (hh / "processes.json").write_text(json.dumps([
                {"id": "gw:1001", "pid": os.getpid(), "create_time": 100.0, "subsystem": "gateway", "alive": True, "health": "healthy"},
            ]))
            (hh / "spawn-ledger.json").write_text(json.dumps([
                {"id": "pid-dup", "pid": os.getpid(), "create_time": 100.0, "alive": True},
                {"id": "pid-999999", "pid": 999999, "subsystem": "cli", "alive": True},
            ]))
            snap = processes.collect_processes(hh, prefer_local=True, runner=lambda *a, **kw: (1, "", "should not call ps"))
            self.assertTrue(snap.get("local"))
            self.assertFalse(snap.get("fallback"))
            self.assertEqual(len(snap["processes"]), 2)
            self.assertEqual(snap["summary"]["total"], 2)
            # Synthetic pid-999999 must still be blocked for stop/restart
            ctrl = processes.ProcessesController(runner=lambda *a, **kw: (0, "ok", ""), hermes_bin="hermes")
            ctrl._apply_snapshot(snap)
            ctrl.handle_key("j")
            self.assertEqual(ctrl.selected_process()["id"], "pid-999999")
            ctrl.handle_key("s")
            self.assertIsNone(ctrl.pending_confirm)
            self.assertTrue(ctrl.status_error)


@unittest.skipUnless(shutil.which("tmux"), "tmux required")
class TestTmuxLiveRenderingConsistency(unittest.TestCase):
    def test_tmux_resize_and_churn_no_stale_footers_or_inspector_overlap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hxp_") as tmp:
            root = Path(tmp)
            tmux_tmp = root / "t"
            tmux_tmp.mkdir()
            home_dir = root / "h"
            home_dir.mkdir()
            state_file = root / "state.json"
            action_log = root / "actions.log"
            fake_hermes = root / "fake_hermes.py"
            fake_hermes.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, pathlib\n"
                f"p = pathlib.Path({str(state_file)!r})\n"
                f"log = pathlib.Path({str(action_log)!r})\n"
                "if sys.argv[1:3] == ['ps', '--json']:\n"
                "    sys.stdout.write(p.read_text()); sys.exit(0)\n"
                "with log.open('a') as f:\n"
                "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "sys.stdout.write('ok ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                "sys.exit(0)\n"
            )
            fake_hermes.chmod(0o755)

            p_alpha = _proc("proc-alpha", pid=101, subsystem="gateway", command="alpha " + "x" * 80)
            p_beta = _proc("proc-beta", pid=102, subsystem="mcp", command="beta-very-long-" + "y" * 90)
            p_gamma = _proc("proc-gamma", pid=103, subsystem="cli", command="gamma")
            state_file.write_text(json.dumps(_snap([p_alpha, p_beta, p_gamma])))

            env = dict(os.environ)
            env["TMUX_TMPDIR"] = str(tmux_tmp)
            env["HERMES_HOME"] = str(home_dir)
            env["HERMES_BIN"] = str(fake_hermes)
            env.pop("TMUX", None)
            env.pop("TMUX_PANE", None)
            env.pop("NO_COLOR", None)
            sock_name = f"hxp_{os.getpid()}"

            def tmux_cmd(*args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    ["tmux", "-L", sock_name, "-f", "/dev/null", *args],
                    env=env,
                    capture_output=True,
                    text=True,
                )

            def wait_for_pane(pred, *, timeout_s: float = 5.0) -> str:
                deadline = time.monotonic() + timeout_s
                last = ""
                while time.monotonic() < deadline:
                    last = tmux_cmd("capture-pane", "-t", "t:0", "-p").stdout
                    if pred(last):
                        return last
                    time.sleep(0.05)
                self.fail(f"Timed out waiting for pane predicate; last capture:\n{last}")

            try:
                repo_root = str(Path(__file__).resolve().parent.parent)
                cmd = f"PYTHONPATH={repo_root} HERMES_BIN={fake_hermes} HERMES_HOME={home_dir} python3 -m hermes_tmux processes --tui"
                res = tmux_cmd("new-session", "-d", "-s", "t", "-x", "130", "-y", "24", cmd)
                self.assertEqual(res.returncode, 0, res.stderr)

                wait_for_pane(lambda s: "Inspector: proc-alpha" in s)

                tmux_cmd("send-keys", "-t", "t:0", "j")
                cap1 = wait_for_pane(lambda s: "Inspector: proc-beta" in s)
                self.assertNotIn("Inspector: proc-betaa", cap1)
                self.assertNotIn("mcpeway", cap1)

                # Churn: proc-alpha exits, proc-beta shifts to idx 0 with shorter command
                p_beta_short = _proc("proc-beta", pid=102, subsystem="cli", command="short")
                state_file.write_text(json.dumps(_snap([p_beta_short, p_gamma])))
                tmux_cmd("send-keys", "-t", "t:0", "r")
                wait_for_pane(lambda s: "2 running" in s and "short" in s)

                # Resize down then back up
                tmux_cmd("resize-window", "-t", "t:0", "-x", "70", "-y", "16")
                cap_small = wait_for_pane(lambda s: s.count("j/k select") == 1 and len(s.splitlines()) <= 16)
                self.assertEqual(cap_small.count("j/k select"), 1)

                tmux_cmd("resize-window", "-t", "t:0", "-x", "130", "-y", "24")
                cap_big = wait_for_pane(lambda s: "Inspector: proc-beta" in s and "short" in s and "beta-very-long" not in s)
                self.assertEqual(cap_big.count("j/k select"), 1)
                self.assertIn("Command", cap_big)
                self.assertIn("short", cap_big)

                # Stop action after churn must target proc-beta (not proc-gamma)
                tmux_cmd("send-keys", "-t", "t:0", "s")
                wait_for_pane(lambda s: "Stop proc-beta" in s)
                tmux_cmd("send-keys", "-t", "t:0", "y")
                wait_for_pane(lambda s: "ok stop proc-beta" in s)
                self.assertIn("stop proc-beta", action_log.read_text())
                self.assertNotIn("stop proc-gamma", action_log.read_text())
            finally:
                tmux_cmd("kill-server")


if __name__ == "__main__":
    unittest.main()
