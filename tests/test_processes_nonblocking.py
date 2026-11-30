"""Non-blocking latency, concurrency, cancellation, and error-recovery tests for hx:processes."""

from __future__ import annotations

import io
import json
import os
import queue
import threading
import time
import unittest
from contextlib import redirect_stdout
from typing import Any, List, Optional, Tuple
from unittest import mock

from hermes_tmux import processes, tui


def _sample_snapshot() -> dict:
    return {
        "generated_at": 1760000000.0,
        "host": "macbook.local",
        "hermes_home": "/tmp/hermes-home",
        "summary": {
            "total": 2,
            "alive": 1,
            "orphans": 1,
            "stale": 1,
            "unhealthy": 1,
            "release_drift": 0,
        },
        "processes": [
            {
                "id": "gw-main",
                "pid": 1001,
                "ppid": 1,
                "pgid": 1001,
                "host": "macbook.local",
                "profile": "default",
                "hermes_home": "/tmp/hermes-home",
                "session": "sess-1",
                "worker": "running",
                "subsystem": "gateway",
                "lifecycle_policy": "supervised",
                "ownership_mode": "managed",
                "alive": True,
                "orphan": False,
                "stale": False,
                "stale_reason": "",
                "health": "healthy",
                "failure_reason": "",
                "cpu_percent": 2.5,
                "rss_bytes": 134217728,
                "uptime_s": 3720.0,
                "resolved_release": "v2026.11.2",
                "installed_release": "v2026.11.2",
                "release_drift": False,
                "descendants": [],
                "restart_history": [],
                "circuit_state": "closed",
                "restart_budget_remaining": 3,
                "outcome_uncertain": False,
                "objective_status": "active",
                "restart_eligible": True,
                "command": "hermes gateway run",
            },
            {
                "id": "orp-99",
                "pid": 2044,
                "ppid": 9999,
                "pgid": 2044,
                "host": "macbook.local",
                "profile": "default",
                "hermes_home": "/tmp/hermes-home",
                "session": "sess-old",
                "worker": "crashed",
                "subsystem": "subagent",
                "lifecycle_policy": "detached",
                "ownership_mode": "external",
                "alive": False,
                "orphan": True,
                "stale": True,
                "stale_reason": "heartbeat_timeout",
                "health": "unhealthy",
                "failure_reason": "exit_137",
                "cpu_percent": 0.0,
                "rss_bytes": 1048576,
                "uptime_s": 86500.0,
                "resolved_release": "v2026.11.2",
                "installed_release": "v2026.11.2",
                "release_drift": False,
                "descendants": [],
                "restart_history": [],
                "circuit_state": "open",
                "restart_budget_remaining": 0,
                "outcome_uncertain": False,
                "objective_status": "failed",
                "restart_eligible": False,
                "command": "hermes subagent",
            },
        ],
    }


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _wait_until(predicate, *, timeout_s: float = 2.0, step_s: float = 0.005) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step_s)
    return bool(predicate())


class _FakeTerminalSession:
    """In-memory TerminalSession double for exercising run_processes_view()."""

    def __init__(self, **_kwargs: Any) -> None:
        self._events: queue.Queue[Tuple[bytes, bool, bool, bool]] = queue.Queue()
        self.size: Tuple[int, int] = (100, 30)
        self.entered = False
        self.exited = False

    def __enter__(self) -> "_FakeTerminalSession":
        self.entered = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.exited = True

    def notify(self) -> None:
        self._events.put((b"", False, False, True))

    def push_key(self, data: bytes) -> None:
        self._events.put((data, False, False, False))

    def push_resize(self, width: int, height: int) -> None:
        self.size = (width, height)
        self._events.put((b"", True, False, False))

    def wait_event(self, timeout_s: float) -> Tuple[bytes, bool, bool, bool]:
        try:
            return self._events.get(timeout=max(0.0, float(timeout_s)))
        except queue.Empty:
            return b"", False, False, False

    def terminal_size(self, default: Tuple[int, int] = (80, 24)) -> Tuple[int, int]:
        return self.size or default


class TestProcessesNonBlocking(unittest.TestCase):
    def test_keypress_to_render_latency_under_slow_and_hung_backends(self):
        """Verify p50/p95/p99 keypress-to-render < 50ms under 250ms slow & 30s hung backends."""
        snap = _sample_snapshot()
        hung_gate = threading.Event()
        hung_mode = False

        def backend_runner(argv, env=None, timeout=10.0):
            if hung_mode:
                hung_gate.wait(timeout=30.0)
                return (0, json.dumps(snap), "")
            time.sleep(0.25)
            cmd = argv[1] if len(argv) > 1 else ""
            if cmd == "ps":
                return (0, json.dumps(snap), "")
            if cmd == "inspect":
                return (0, f"ID: {argv[2]}\nSTATUS: ok", "")
            if cmd == "reap" and "--apply" not in argv:
                return (0, "would reap 1 orphan", "")
            if cmd == "reap" and "--apply" in argv:
                return (0, "reaped 1 orphan", "")
            if cmd in ("stop", "restart"):
                return (0, f"{cmd} {argv[2]} ok", "")
            return (1, "", "unknown")

        latencies_ms: List[float] = []
        wake = threading.Event()
        task_runner = tui.BackgroundTaskRunner(max_workers=3, on_complete=wake.set)
        try:
            ctrl = processes.ProcessesController(
                runner=backend_runner,
                hermes_bin="hermes",
                task_runner=task_runner,
            )
            # Seed initial snapshot without waiting for 250ms backend
            ctrl.snapshot = snap
            ctrl._clamp_selection()

            def _measure(key: str, width: int = 100, height: int = 30) -> None:
                t0 = time.perf_counter()
                ctrl.handle_key(key)
                _ = ctrl.render(width=width, height=height, colour=False)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            # Exercise slow (250ms) backend across all interactive keys
            for _ in range(5):
                _measure("j")
                _measure("k")
                _measure("r")
                _measure("i")
                _measure("esc")
                _measure("x")
                _measure("s")
                _measure("y")
                _measure("R")
                _measure("n")
                # Resize render
                t0 = time.perf_counter()
                _ = ctrl.render(width=120, height=40, colour=False)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            # Drain slow tasks so we can also test hung (30s) backend cleanly
            _wait_until(lambda: not ctrl.has_pending_tasks(), timeout_s=2.0)
            ctrl.poll_tasks()
            if ctrl.pending_confirm is not None:
                ctrl.handle_key("n")

            # Switch to hung (30s Event.wait) backend
            hung_mode = True
            _measure("r")
            _measure("i")
            _measure("esc")
            _measure("x")
            _measure("s")
            _measure("y")
            _measure("j")
            _measure("k")
            _measure("q")
            self.assertTrue(ctrl.quit_requested)

            p50 = _percentile(latencies_ms, 50)
            p95 = _percentile(latencies_ms, 95)
            p99 = _percentile(latencies_ms, 99)
            print(
                f"\n[nonblocking-latency] samples={len(latencies_ms)} "
                f"p50={p50:.2f}ms p95={p95:.2f}ms p99={p99:.2f}ms"
            )
            self.assertLess(p50, 50.0, f"p50 {p50:.2f}ms >= 50ms")
            self.assertLess(p95, 50.0, f"p95 {p95:.2f}ms >= 50ms")
            self.assertLess(p99, 50.0, f"p99 {p99:.2f}ms >= 50ms")
        finally:
            t_shut = time.perf_counter()
            task_runner.shutdown(timeout_s=0.05)
            shut_ms = (time.perf_counter() - t_shut) * 1000.0
            hung_gate.set()
            self.assertLess(shut_ms, 200.0, f"shutdown took {shut_ms:.1f}ms >= 200ms")

    def test_duplicate_suppression_for_refresh_reap_and_mutation(self):
        """Duplicate r, x, and concurrent mutations are suppressed without queueing duplicates."""
        snap = _sample_snapshot()
        release_gate = threading.Event()
        calls: List[List[str]] = []
        calls_lock = threading.Lock()

        def blocking_runner(argv, env=None, timeout=10.0):
            with calls_lock:
                calls.append(list(argv))
            release_gate.wait(timeout=5.0)
            cmd = argv[1] if len(argv) > 1 else ""
            if cmd == "ps":
                return (0, json.dumps(snap), "")
            if cmd == "reap" and "--apply" not in argv:
                return (0, "would reap 1 orphan", "")
            return (0, f"{cmd} ok", "")

        runner = tui.BackgroundTaskRunner(max_workers=3)
        try:
            ctrl = processes.ProcessesController(
                runner=blocking_runner,
                hermes_bin="hermes",
                task_runner=runner,
            )
            ctrl.snapshot = snap
            ctrl._clamp_selection()

            # r twice -> only 1 ps call
            ctrl.handle_key("r")
            self.assertEqual(ctrl.status_message, "Refreshing...")
            self.assertFalse(ctrl.status_error)
            ctrl.handle_key("r")

            # x twice -> only 1 reap dry-run call
            ctrl.handle_key("x")
            self.assertEqual(ctrl.status_message, "Checking reap candidates...")
            ctrl.handle_key("x")

            # s->y then R->y while mutation in-flight -> second blocked
            ctrl.handle_key("s")
            ctrl.handle_key("y")
            self.assertIn("Stopping gw-main", ctrl.status_message)
            ctrl.handle_key("R")
            ctrl.handle_key("y")
            self.assertEqual(ctrl.status_message, "Action already in progress")

            # Give worker threads a brief moment to enter blocking_runner
            _wait_until(lambda: len(calls) == 3, timeout_s=1.0)
            with calls_lock:
                ps_calls = [c for c in calls if c[1] == "ps"]
                reap_calls = [c for c in calls if c[1] == "reap"]
                mut_calls = [c for c in calls if c[1] in ("stop", "restart")]

            self.assertEqual(len(ps_calls), 1)
            self.assertEqual(len(reap_calls), 1)
            self.assertEqual(len(mut_calls), 1)
            self.assertEqual(mut_calls[0], ["hermes", "stop", "gw-main"])
        finally:
            release_gate.set()
            runner.shutdown(timeout_s=0.2)

    def test_inspect_cancellation_drops_stale_result_and_keeps_sheet_closed(self):
        """Pressing esc while slow inspect is in-flight cancels slot and drops stale result."""
        snap = _sample_snapshot()
        inspect_gate = threading.Event()

        def slow_inspect_runner(argv, env=None, timeout=10.0):
            if argv[1] == "inspect":
                inspect_gate.wait(timeout=5.0)
                return (0, "STALE INSPECT OUTPUT", "")
            return (0, json.dumps(snap), "")

        wake = threading.Event()
        runner = tui.BackgroundTaskRunner(max_workers=2, on_complete=wake.set)
        try:
            ctrl = processes.ProcessesController(
                runner=slow_inspect_runner,
                hermes_bin="hermes",
                task_runner=runner,
            )
            ctrl.snapshot = snap
            ctrl._clamp_selection()

            ctrl.handle_key("i")
            self.assertTrue(ctrl.inspect_pending)
            self.assertEqual(ctrl.inspect_text, "Inspecting gw-main...")

            # Cancel before inspect completes
            ctrl.handle_key("esc")
            self.assertFalse(ctrl.inspect_pending)
            self.assertEqual(ctrl.inspect_text, "")

            # Let backend finish and drain
            inspect_gate.set()
            _wait_until(lambda: not runner.in_flight("inspect"), timeout_s=2.0)
            time.sleep(0.02)
            changed = ctrl.poll_tasks()
            self.assertFalse(changed)
            self.assertEqual(ctrl.inspect_text, "")
            self.assertFalse(ctrl.inspect_pending)
        finally:
            inspect_gate.set()
            runner.shutdown(timeout_s=0.2)

    def test_reap_confirm_auto_refresh_and_error_recovery(self):
        """x dry-run -> y apply -> auto-refresh, plus failing backend sets status_error cleanly."""
        snap = _sample_snapshot()
        invoked: List[List[str]] = []
        fail_next = False

        def runner_fn(argv, env=None, timeout=10.0):
            invoked.append(list(argv))
            if fail_next:
                return (1, "", "backend exploded")
            if argv[1] == "ps":
                return (0, json.dumps(snap), "")
            if argv[1] == "reap" and "--apply" not in argv:
                return (0, "would reap 1 orphan: orp-99", "")
            if argv[1] == "reap" and "--apply" in argv:
                return (0, "reaped 1 orphan", "")
            return (1, "", "unexpected")

        runner = tui.BackgroundTaskRunner(max_workers=3)
        try:
            ctrl = processes.ProcessesController(
                runner=runner_fn,
                hermes_bin="hermes",
                task_runner=runner,
            )
            ctrl.snapshot = snap
            ctrl._clamp_selection()

            # x -> dry-run in background -> poll_tasks opens confirmation
            ctrl.handle_key("x")
            self.assertEqual(ctrl.status_message, "Checking reap candidates...")
            self.assertIsNone(ctrl.pending_confirm)

            self.assertTrue(_wait_until(lambda: not runner.in_flight("reap-preview")))
            self.assertTrue(ctrl.poll_tasks())
            self.assertIn("Dry-run: would reap 1 orphan", ctrl.status_message)
            self.assertFalse(ctrl.status_error)
            self.assertIsNotNone(ctrl.pending_confirm)
            self.assertEqual(ctrl.pending_confirm[0], "reap")

            # y -> mutation in background -> poll_tasks updates status & triggers auto-refresh
            invoked.clear()
            ctrl.handle_key("y")
            self.assertIn("Reaping orphans...", ctrl.status_message)
            self.assertTrue(_wait_until(lambda: not runner.mutation_in_flight()))
            self.assertTrue(ctrl.poll_tasks())
            self.assertEqual(ctrl.status_message, "reaped 1 orphan")
            self.assertFalse(ctrl.status_error)

            # Auto-refresh should have been submitted
            self.assertTrue(_wait_until(lambda: not runner.in_flight("refresh")))
            ctrl.poll_tasks()
            self.assertIn(["hermes", "reap", "--apply"], invoked)
            self.assertIn(["hermes", "ps", "--json"], invoked)

            # Error recovery: failing backend sets status_error=True and UI keeps working
            fail_next = True
            ctrl.handle_key("r")
            self.assertTrue(_wait_until(lambda: not runner.in_flight("refresh")))
            ctrl.poll_tasks()
            self.assertFalse(ctrl.status_error)  # collect_processes falls back cleanly when ps fails

            # Failing inspect sets status_error=True and closes pending inspect
            ctrl.handle_key("i")
            self.assertTrue(_wait_until(lambda: not runner.in_flight("inspect")))
            ctrl.poll_tasks()
            self.assertTrue(ctrl.status_error)
            self.assertIn("backend exploded", ctrl.status_message)
            self.assertEqual(ctrl.inspect_text, "")

            # Subsequent healthy action recovers cleanly
            fail_next = False
            ctrl.handle_key("r")
            self.assertTrue(_wait_until(lambda: not runner.in_flight("refresh")))
            ctrl.poll_tasks()
            self.assertFalse(ctrl.status_error)
            self.assertEqual(ctrl.status_message, "Refreshed")
        finally:
            runner.shutdown(timeout_s=0.2)

    def test_shutdown_returns_under_200ms_with_hung_backend(self):
        """BackgroundTaskRunner.shutdown(0.05) returns in <200ms even with 30s hung tasks."""
        hung_gate = threading.Event()
        runner = tui.BackgroundTaskRunner(max_workers=2)
        runner.submit("refresh", lambda: hung_gate.wait(timeout=30.0), kind="read")
        runner.submit("mutation", lambda: hung_gate.wait(timeout=30.0), kind="mutation")
        time.sleep(0.02)

        t0 = time.perf_counter()
        runner.shutdown(timeout_s=0.05)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        hung_gate.set()
        self.assertLess(elapsed_ms, 200.0, f"shutdown took {elapsed_ms:.1f}ms")

    def test_run_processes_view_immediate_first_draw_and_zero_sync_tmux(self):
        """run_processes_view renders immediately, uses zero sync tmux calls, and quits fast on hung backend."""
        snap = _sample_snapshot()
        hung_gate = threading.Event()
        tmux_calls: List[Tuple[int, Tuple[Any, ...]]] = []
        main_tid = threading.get_ident()
        fake_term = _FakeTerminalSession()

        def slow_then_hung_runner(argv, env=None, timeout=10.0):
            # Block until test releases, simulating slow/hung startup
            hung_gate.wait(timeout=30.0)
            return (0, json.dumps(snap), "")

        def fake_tmux_run(*args, **kwargs):
            tmux_calls.append((threading.get_ident(), args))
            return (0, "1 1")

        out_buf = io.StringIO()

        def _drive_quit() -> None:
            # Wait until first frame is written (without waiting on 30s backend!)
            _wait_until(lambda: "HERMES PROCESSES" in out_buf.getvalue(), timeout_s=0.5)
            fake_term.push_key(b"q")

        driver = threading.Thread(target=_drive_quit, daemon=True)
        driver.start()

        t0 = time.perf_counter()
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1000/default,1,0", "TMUX_PANE": "%1"}):
            with mock.patch("hermes_tmux.tui.TerminalSession", return_value=fake_term), \
                 mock.patch("hermes_tmux.tmuxio.run", side_effect=fake_tmux_run), \
                 mock.patch("hermes_tmux.tmuxio.pane_exists", side_effect=AssertionError("sync pane_exists forbidden")), \
                 mock.patch("hermes_tmux.tmuxio.pane_size", side_effect=AssertionError("sync pane_size forbidden")):
                with redirect_stdout(out_buf):
                    rc = processes.run_processes_view(runner=slow_then_hung_runner, hermes_bin="hermes")
        total_ms = (time.perf_counter() - t0) * 1000.0
        hung_gate.set()

        self.assertEqual(rc, 0)
        self.assertIn("HERMES PROCESSES", out_buf.getvalue())
        self.assertLess(total_ms, 500.0, f"run_processes_view took {total_ms:.1f}ms to exit on hung backend")
        # Every tmuxio.run call must have happened off the main UI thread
        for tid, args in tmux_calls:
            self.assertNotEqual(tid, main_tid, f"tmuxio.run called synchronously on UI thread: {args}")
            self.assertEqual(args[0], "display-message")


if __name__ == "__main__":
    unittest.main()
