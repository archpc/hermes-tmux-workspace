"""Tests for non-blocking hx:agents action dispatch and tmux probe throttling."""

from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes_tmux import watch


class TestFollowActionController(unittest.TestCase):
    def test_transcript_actions_acknowledge_fast_dedupe_and_deliver_result(self):
        cases = (
            ("copy", "Copying...", "Copied transcript"),
            ("open", "Exporting...", "Opened in CotEditor"),
            ("finder", "Opening Finder...", "Revealed in Finder"),
        )
        for act_name, expected_busy, expected_done in cases:
            with self.subTest(act_name=act_name):
                started = threading.Event()
                calls = []
                woke = threading.Event()

                def slow_transcript(action: str, *, ref: str, home=None):
                    calls.append((action, ref))
                    started.set()
                    time.sleep(0.30)
                    return True, expected_done, None

                ctrl = watch.FollowActionController(
                    on_complete=woke.set,
                    transcript_action_fn=slow_transcript,
                )
                try:
                    t0 = time.monotonic()
                    msg, is_err, _until = ctrl.submit(act_name, "deleg_1#0")
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    self.assertLess(elapsed_ms, 50.0)
                    self.assertEqual(msg, expected_busy)
                    self.assertFalse(is_err)
                    self.assertTrue(started.wait(timeout=1.0))

                    # Duplicate submission while in-flight is suppressed
                    t1 = time.monotonic()
                    dup_msg, dup_err, _dup_until = ctrl.submit(act_name, "deleg_1#0")
                    dup_ms = (time.monotonic() - t1) * 1000.0
                    self.assertLess(dup_ms, 50.0)
                    self.assertEqual(dup_msg, "Action already in progress")
                    self.assertFalse(dup_err)

                    self.assertTrue(woke.wait(timeout=2.0))
                    res = ctrl.drain_results()
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res[0], expected_done)
                    self.assertFalse(res[1])
                    self.assertEqual(calls, [(act_name, "deleg_1#0")])
                finally:
                    ctrl.shutdown(timeout_s=0.05)

    def test_open_tab_acknowledges_fast_dedupes_and_delivers_result(self):
        started = threading.Event()
        woke = threading.Event()
        calls = []

        def slow_open_tab(ref: str, *, home=None, key=None):
            calls.append((ref, home, key))
            started.set()
            time.sleep(0.30)
            return True, "Opened tab deleg_2#0"

        ctrl = watch.FollowActionController(
            on_complete=woke.set,
            open_tab_fn=slow_open_tab,
            home=Path("/tmp/hx-home"),
            key="sess-key",
        )
        try:
            t0 = time.monotonic()
            msg, is_err, _ = ctrl.submit("tab", "deleg_2#0")
            self.assertLess((time.monotonic() - t0) * 1000.0, 50.0)
            self.assertEqual(msg, "Opening tab...")
            self.assertFalse(is_err)
            self.assertTrue(started.wait(timeout=1.0))

            dup_msg, dup_err, _ = ctrl.submit("tab", "deleg_2#0")
            self.assertEqual(dup_msg, "Action already in progress")
            self.assertFalse(dup_err)

            self.assertTrue(woke.wait(timeout=2.0))
            res = ctrl.drain_results()
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res[0], "Opened tab deleg_2#0")
            self.assertFalse(res[1])
            self.assertEqual(calls, [("deleg_2#0", Path("/tmp/hx-home"), "sess-key")])
        finally:
            ctrl.shutdown(timeout_s=0.05)

    def test_error_recovery_and_subsequent_dispatch(self):
        woke = threading.Event()
        attempt = 0

        def flaky_transcript(action: str, *, ref: str, home=None):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise RuntimeError("pbcopy exploded")
            return False, "No session log", None

        ctrl = watch.FollowActionController(
            on_complete=woke.set,
            transcript_action_fn=flaky_transcript,
        )
        try:
            ctrl.submit("copy", "deleg_err#0")
            self.assertTrue(woke.wait(timeout=2.0))
            res1 = ctrl.drain_results()
            self.assertIsNotNone(res1)
            assert res1 is not None
            self.assertIn("pbcopy exploded", res1[0])
            self.assertTrue(res1[1])

            woke.clear()
            ctrl.submit("copy", "deleg_err#0")
            self.assertTrue(woke.wait(timeout=2.0))
            res2 = ctrl.drain_results()
            self.assertIsNotNone(res2)
            assert res2 is not None
            self.assertEqual(res2[0], "No session log")
            self.assertTrue(res2[1])
        finally:
            ctrl.shutdown(timeout_s=0.05)

    def test_clean_shutdown_does_not_hang_on_slow_task(self):
        started = threading.Event()

        def very_slow_tab(ref: str, *, home=None, key=None):
            started.set()
            time.sleep(0.50)
            return True, "done"

        ctrl = watch.FollowActionController(open_tab_fn=very_slow_tab)
        ctrl.submit("tab", "deleg_hang#0")
        self.assertTrue(started.wait(timeout=1.0))

        t0 = time.monotonic()
        ctrl.shutdown(timeout_s=0.05)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertLess(elapsed_ms, 200.0)


class TestWatchSetWakeupAndProbeCache(unittest.TestCase):
    def test_watchset_wakeup_pipe_wakes_wait_immediately(self):
        ws = watch.WatchSet()
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)
        try:
            ws.watch_wakeup(r_fd)
            t = threading.Timer(0.05, lambda: os.write(w_fd, b"x"))
            t.start()
            t0 = time.monotonic()
            ws.wait(2.0)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            t.join(timeout=1.0)
            self.assertTrue(ws.wakeup_ready)
            self.assertLess(elapsed_ms, 500.0)
            self.assertTrue(watch._drain_fd(r_fd))
        finally:
            ws.unwatch_wakeup()
            ws.close()
            os.close(r_fd)
            os.close(w_fd)

    def test_pane_probe_cache_throttles_and_refreshes_on_winch_or_interval(self):
        exists_calls = 0
        size_calls = 0

        def fake_exists(_pane_id: str) -> bool:
            nonlocal exists_calls
            exists_calls += 1
            return True

        def fake_size(_pane_id: str):
            nonlocal size_calls
            size_calls += 1
            return (100 + size_calls, 30)

        cache = watch._PaneProbeCache("%1", probe_interval_s=2.0)
        # Initial probe
        self.assertTrue(cache.check_exists(10.0, exists_fn=fake_exists))
        self.assertEqual(cache.get_size(10.0, size_fn=fake_size), (101, 30))
        self.assertEqual((exists_calls, size_calls), (1, 1))

        # Rapid navigation within 2.0s uses cached values (0 tmux probes)
        for i in range(25):
            t = 10.0 + i * 0.05
            self.assertTrue(cache.check_exists(t, exists_fn=fake_exists))
            self.assertEqual(cache.get_size(t, size_fn=fake_size), (101, 30))
        self.assertEqual((exists_calls, size_calls), (1, 1))

        # SIGWINCH invalidates size immediately without waiting 2.0s
        cache.invalidate_size()
        self.assertEqual(cache.get_size(11.3, size_fn=fake_size), (102, 30))
        self.assertEqual((exists_calls, size_calls), (1, 2))

        # After >= 2.0s, both probes refresh
        self.assertTrue(cache.check_exists(12.1, exists_fn=fake_exists))
        self.assertEqual(cache.get_size(13.4, size_fn=fake_size), (103, 30))
        self.assertEqual((exists_calls, size_calls), (2, 3))


class TestRunFollowNonblockingLoop(unittest.TestCase):
    def test_run_follow_dispatches_slow_action_and_throttles_tmux_probes(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)

        drawn_statuses = []
        exists_calls = 0
        size_calls = 0
        action_done = threading.Event()

        def fake_meta(_pane_id: str):
            # One tmux call answers BOTH liveness and visibility.
            nonlocal exists_calls
            exists_calls += 1
            return True, True

        def fake_size(_pane_id: str):
            nonlocal size_calls
            size_calls += 1
            return (100, 24)

        def fake_compose(
            home,
            session_label,
            pane_id,
            key,
            *,
            size=None,
            selected_key=None,
            controls=False,
            status_message="",
            status_error=False,
            hit_map=None,
        ):
            if hit_map is not None:
                hit_map.clear()
                hit_map.update(
                    {
                        "worker_order": ["deleg_a#0", "deleg_b#0"],
                        "controls": {},
                        "row_to_worker": {},
                        "has_live": False,
                    }
                )
            return f"sel={selected_key}|status={status_message}|err={status_error}"

        def fake_draw(text: str, pane_id: str, size=None):
            drawn_statuses.append(text)

        def slow_transcript(act_name: str, *, ref: str, home=None):
            time.sleep(0.30)
            action_done.set()
            return True, f"Copied {ref}", None

        fake_stdin = mock.MagicMock()
        fake_stdin.fileno.return_value = r_fd

        def feed_inputs():
            time.sleep(0.05)
            # Rapid navigation + 'c' action + duplicate 'c'
            os.write(w_fd, b"jjk")
            time.sleep(0.02)
            os.write(w_fd, b"c")
            time.sleep(0.02)
            os.write(w_fd, b"c")
            action_done.wait(timeout=2.0)
            time.sleep(0.08)
            os.close(w_fd)
            # Trigger KeyboardInterrupt cleanly by closing stdin and raising via signal/exit
            # Wait: closing w_fd causes EOF on stdin, not exit; send SIGTERM to self instead.
            os.kill(os.getpid(), 15)  # SIGTERM -> _stop -> KeyboardInterrupt

        feeder = threading.Thread(target=feed_inputs, daemon=True)
        try:
            with mock.patch.dict(os.environ, {"TMUX_PANE": "%99"}), \
                 mock.patch("hermes_tmux.watch.enabled", return_value=True), \
                 mock.patch("hermes_tmux.watch.read_layout", return_value={"session_name": "test"}), \
                 mock.patch("hermes_tmux.watch.coordinator_alive", return_value=True), \
                 mock.patch("hermes_tmux.watch.collect_paths", return_value=([], [])), \
                 mock.patch("hermes_tmux.watch.compose_for_pane", side_effect=fake_compose), \
                 mock.patch("hermes_tmux.watch._draw", side_effect=fake_draw), \
                 mock.patch("hermes_tmux.watch._probe_pane_meta", side_effect=fake_meta), \
                 mock.patch("hermes_tmux.tmuxio.pane_size", side_effect=fake_size), \
                 mock.patch("hermes_tmux.transcript.interactive_tty", return_value=lambda: None), \
                 mock.patch("hermes_tmux.transcript.quiet_tty", return_value=lambda: None), \
                 mock.patch("hermes_tmux.transcript.run_transcript_action", side_effect=slow_transcript), \
                 mock.patch("os.isatty", return_value=True), \
                 mock.patch("sys.stdin", fake_stdin):
                feeder.start()
                rc = watch.run_follow(home=Path("/tmp/hx-test"), key="k1")
                self.assertEqual(rc, 0)
        finally:
            feeder.join(timeout=2.0)
            try:
                os.close(r_fd)
            except OSError:
                pass
            try:
                os.close(w_fd)
            except OSError:
                pass

        # Should have drawn immediate feedback, duplicate notice, and final completion
        self.assertTrue(any("status=Copying..." in s for s in drawn_statuses), drawn_statuses)
        self.assertTrue(any("status=Action already in progress" in s for s in drawn_statuses), drawn_statuses)
        self.assertTrue(any("status=Copied deleg_b#0" in s for s in drawn_statuses), drawn_statuses)
        # Rapid j/j/k/c/c within <1s must not re-probe tmux on every keypress
        self.assertEqual(exists_calls, 1)
        self.assertEqual(size_calls, 1)


if __name__ == "__main__":
    unittest.main()
