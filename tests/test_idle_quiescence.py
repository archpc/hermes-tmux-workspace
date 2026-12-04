"""Deterministic regression tests for the Tier 1 idle-work eliminations.

Campaign ``stack-energy-perf-2026-12`` / workstream A. Every test here is
offline: no tmux server, no ``hermes`` child, no timing races beyond a bounded
``wait``. Each one pins ONE property that was previously paid for on a timer:

* ``reconcile_tabs`` spawn budget (batched ``list-panes -a`` + hoisted formats)
* the ``list-panes -a`` failure must not retire live tabs
* pane size read from the pane's own tty, with SIGWINCH as the change signal
* ``collect_paths`` skipped on a transcript-only wake
* ``run_tail`` blocking on events when no ``think`` preview is held
* detached-pane gating and its fail-open behaviour
* ``hx:processes``: no ``hermes ps`` spawn on a routine poll, and no freeze
  when a refresh slot is lost
"""

import json
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from hermes_tmux import processes, transcript, tui, watch


# --------------------------------------------------------------------------- #
# A fake tmux server, answering the exact argv the coordinator issues
# --------------------------------------------------------------------------- #

class FakeTmux:
    """Answers ``tmux`` argv shapes and records every spawn.

    Deliberately a *command* model, not a mock of ``tmuxio``: the real
    ``tmuxio`` helpers run on top of it, so ``run`` calls are the true spawn
    count per pass.
    """

    def __init__(self, panes, windows=None, fail_list_panes_a=False):
        self.panes = dict(panes)                      # pane id -> window id
        self.windows = set(windows if windows is not None else panes.values())
        self.fail_list_panes_a = fail_list_panes_a
        self.calls = []

    def by_subcommand(self):
        counts = {}
        for argv in self.calls:
            counts[argv[0]] = counts.get(argv[0], 0) + 1
        return counts

    def count(self, *prefix):
        return sum(1 for argv in self.calls if tuple(argv[:len(prefix)]) == tuple(prefix))

    def run(self, *args, timeout=5.0):
        argv = [str(a) for a in args]
        self.calls.append(argv)
        cmd = argv[0]

        if cmd == "list-panes":
            if "-a" in argv:
                if self.fail_list_panes_a:
                    return 1, ""
                return 0, "".join("%s\t%s\n" % (p, w) for p, w in self.panes.items())
            target = argv[argv.index("-t") + 1] if "-t" in argv else ""
            rows = "".join("%s\t%s\t0\t1\t0\ttail\t\n" % (p, w)
                           for p, w in self.panes.items() if w == target)
            return 0, rows

        if cmd == "list-windows":
            return 0, "".join("%s\twin\t0\t0\t$1\n" % w for w in sorted(self.windows))

        if cmd == "list-sessions":
            return 0, "$1\t\n"

        if cmd == "show-options":
            if "-gwv" in argv:
                option = argv[-1]
                if option == "window-status-format":
                    return 0, "#I:#W#F\n"
                return 0, "#I:#W#F\n"
            return 0, "@hx 1\n"

        if cmd == "display-message":
            fmt = argv[-1]
            target = argv[argv.index("-t") + 1] if "-t" in argv else ""
            if fmt == "#{pane_id}":
                return 0, (target + "\n") if target in self.panes else ""
            if fmt == "#{window_id}":
                return 0, (self.panes.get(target, "") + "\n") if target in self.panes else ""
            if fmt == "#{session_id}":
                return 0, "$1\n"
            if "session_attached" in fmt and "window_id" in fmt:
                # Nobody attached: no tab counts as seen, so the pass is quiet.
                return 0, "0 %0\n"
            if "session_attached" in fmt and "window_active" in fmt:
                return 0, "%s 1 0\n" % target
            return 0, "\n"

        if cmd == "set-option":
            return 0, ""
        return 0, ""


def _layout(tabs):
    return {
        "session_id": "$1",
        "session_name": "s",
        "created": time.time() - 600.0,
        "tabs": {k: dict(v) for k, v in tabs.items()},
        "dismissed": {},
        "aux": {},
        "workers_window": "",
    }


class ReconcileSpawnBudgetTest(unittest.TestCase):
    """The tab bar must be checked with one snapshot, not a per-tab cascade."""

    TAB_COUNT = 7

    def _tabs(self):
        return {
            "k%d" % i: {"window": "@%d" % (i + 1), "pane": "%%%d" % (i + 1),
                        "opened": time.time() - 60.0}
            for i in range(self.TAB_COUNT)
        }

    def _run_pass(self, fake, layout):
        patcher = mock.patch.object(watch.tmuxio, "run", side_effect=fake.run)
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(watch, "read_layout",
                               side_effect=lambda *a, **k: json.loads(json.dumps(layout))), \
             mock.patch.object(watch, "update_layout", side_effect=lambda k, apply_fn, home=None: layout), \
             mock.patch.object(watch, "_kind", return_value="run"), \
             mock.patch.object(watch, "pane_header", return_value="head"), \
             mock.patch.object(watch, "_log_path", return_value=None):
            fake.calls = []
            watch.reconcile_tabs("k", [], None, now=time.time())
        return fake

    def test_one_snapshot_and_hoisted_formats_per_pass(self):
        panes = {"%%%d" % i: "@%d" % i for i in range(1, self.TAB_COUNT + 1)}
        fake = FakeTmux(panes)
        layout = _layout(self._tabs())
        self._run_pass(fake, layout)

        self.assertEqual(fake.count("list-panes", "-a"), 1,
                         "the whole tab bar must come from one list-panes -a")
        self.assertEqual(fake.count("show-options", "-gwv"), 0,
                         "no tab is decorated, so no global option is read")
        self.assertLessEqual(fake.count("display-message"), 2,
                             "existence/window/membership must not use display-message")
        total = len(fake.calls)
        self.assertLess(total, 20,
                        "reconcile pass must stay well under the old 33 spawns, got %d: %r"
                        % (total, fake.by_subcommand()))

    def test_snapshot_failure_never_retires_a_live_tab(self):
        """A failed list-panes -a is not evidence: fall back, keep the tab."""
        panes = {"%%%d" % i: "@%d" % i for i in range(1, self.TAB_COUNT + 1)}
        fake = FakeTmux(panes, fail_list_panes_a=True)
        layout = _layout(self._tabs())
        self._run_pass(fake, layout)

        self.assertIsNone(watch.TabSnapshot.read(), "a failed snapshot is None")
        self.assertEqual(layout["dismissed"], {},
                         "no tab may be dismissed when tmux did not answer")
        self.assertEqual(len(layout["tabs"]), self.TAB_COUNT)
        self.assertGreater(fake.count("display-message"), 0,
                           "a missing snapshot must fall back to asking the pane")

    def test_snapshot_parsing(self):
        snap = watch.TabSnapshot([("%1", "@1"), ("%2", "@1"), ("%3", "@2")])
        self.assertTrue(snap.has_pane("%1"))
        self.assertFalse(snap.has_pane("%9"))
        self.assertEqual(snap.window_of("%3"), "@2")
        self.assertTrue(snap.has_window("@1"))
        self.assertFalse(snap.has_window("@9"))


# --------------------------------------------------------------------------- #
# follow: pane size, visibility, watch-set cache
# --------------------------------------------------------------------------- #

class PaneProbeCacheTest(unittest.TestCase):

    def test_size_comes_from_the_tty_without_a_tmux_spawn(self):
        cache = watch._PaneProbeCache("%1")
        spawns = []
        with mock.patch.object(watch, "_stdout_size", return_value=(120, 40)), \
             mock.patch.object(watch.tmuxio, "pane_size",
                               side_effect=lambda pid: spawns.append(pid) or (80, 24)):
            self.assertEqual(cache.get_size(0.0), (120, 40))
            # No timer any more: within the old 2 s interval the cached size stands.
            self.assertEqual(cache.get_size(0.5), (120, 40))
            self.assertEqual(cache.get_size(1.9), (120, 40))
            # SIGWINCH invalidates; the new tty size is read at once.
            cache.invalidate_size()
            with mock.patch.object(watch, "_stdout_size", return_value=(100, 30)):
                self.assertEqual(cache.get_size(2.0), (100, 30))
        self.assertEqual(spawns, [], "pane size must never spawn tmux when stdout is a tty")

    def test_non_tty_stdout_falls_back_to_tmux_and_is_throttled(self):
        cache = watch._PaneProbeCache("%1")
        calls = []
        with mock.patch.object(watch, "_stdout_size", return_value=None), \
             mock.patch.object(watch.tmuxio, "pane_size",
                               side_effect=lambda pid: calls.append(pid) or (80, 24)):
            self.assertEqual(cache.get_size(0.0), (80, 24))
            self.assertEqual(cache.get_size(0.5), (80, 24))
            self.assertEqual(len(calls), 1, "the tmux fallback keeps the old throttle")
            cache.invalidate_size()
            self.assertEqual(cache.get_size(0.6), (80, 24))
            self.assertEqual(len(calls), 2, "an invalidation forces one fresh read")

    def test_probe_answers_liveness_and_visibility_in_one_call(self):
        cache = watch._PaneProbeCache("%1")
        calls = []

        def meta(pane_id):
            calls.append(pane_id)
            return True, False

        self.assertEqual(cache.probe(0.0, meta_fn=meta), (True, False))
        self.assertEqual(cache.probe(1.0, meta_fn=meta), (True, False),
                         "a cached probe must not re-ask tmux")
        self.assertEqual(len(calls), 1)
        self.assertEqual(cache.probe(2.5, meta_fn=meta), (True, False))
        self.assertEqual(len(calls), 2)

    def test_probe_fails_open(self):
        cache = watch._PaneProbeCache("%1")

        def boom(pane_id):
            raise RuntimeError("tmux went away")

        self.assertEqual(cache.probe(0.0, meta_fn=boom), (True, True),
                         "an error must never mark a live pane dead or hidden")

    def test_meta_format_parsing(self):
        with mock.patch.object(watch.tmuxio, "run", return_value=(0, "%7 1 2\n")):
            self.assertEqual(watch._probe_pane_meta("%7"), (True, True))
        with mock.patch.object(watch.tmuxio, "run", return_value=(0, "%7 0 1\n")):
            self.assertEqual(watch._probe_pane_meta("%7"), (True, False))
        with mock.patch.object(watch.tmuxio, "run", return_value=(1, "")):
            self.assertEqual(watch._probe_pane_meta("%7"), (False, True),
                             "no answer is not this pane (pane_exists rule), but stays visible")

    def test_hidden_pane_drops_to_the_slow_cadence(self):
        self.assertEqual(watch._follow_timeout(True, True), watch._FOLLOW_RUNNING_WAKE_S)
        self.assertEqual(watch._follow_timeout(False, True), watch._FOLLOW_WAKE_S)
        self.assertEqual(watch._follow_timeout(True, False, interactive=False),
                         watch._FOLLOW_WAKE_S,
                         "an unseen pane with no input channel must not keep the 2 s cadence")

    def test_hidden_but_typeable_pane_keeps_the_normal_cadence(self):
        self.assertEqual(watch._follow_timeout(True, False, interactive=True),
                         watch._FOLLOW_RUNNING_WAKE_S,
                         "a keystroke can arrive on a detached session and must be answered")

    def test_status_deadline_still_wins(self):
        self.assertAlmostEqual(watch._follow_timeout(False, True, status_until=100.5, now=100.0),
                               0.5)


class PathSetCacheTest(unittest.TestCase):

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name) / "live"
        self.root.mkdir()
        self.addCleanup(self.tmp.cleanup)

    def test_rescan_only_when_the_root_changes(self):
        cache = watch._PathSetCache()
        with mock.patch("hermes_tmux.state.live_root", return_value=self.root):
            self.assertTrue(cache.stale(None, include_db=True), "first pass must scan")
            cache.remember(None, include_db=True, dirs=[self.root], files=[self.root / "a"])
            self.assertFalse(cache.stale(None, include_db=True),
                             "a transcript append must not re-derive the watch set")
            self.assertEqual(cache.dirs, [self.root])
            self.assertEqual(cache.files, [self.root / "a"])

            # A delegation dir appears: the root's mtime moves.
            stat = self.root.stat()
            os.utime(self.root, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            self.assertTrue(cache.stale(None, include_db=True))

    def test_coordinator_toggle_and_explicit_invalidate(self):
        cache = watch._PathSetCache()
        with mock.patch("hermes_tmux.state.live_root", return_value=self.root):
            cache.remember(None, include_db=True, dirs=[], files=[])
            self.assertFalse(cache.stale(None, include_db=True))
            self.assertTrue(cache.stale(None, include_db=False),
                            "the coordinator dying must re-sync to watch state.db")
            cache.invalidate()
            self.assertTrue(cache.stale(None, include_db=True))


# --------------------------------------------------------------------------- #
# tail: no 1 Hz timer unless a think preview is held
# --------------------------------------------------------------------------- #

class TailWaitTest(unittest.TestCase):

    def test_idle_waits_on_events_not_on_a_one_second_timer(self):
        self.assertEqual(transcript._tail_wait_s(False, "", 0.0), transcript._PANE_CHECK_S)
        self.assertAlmostEqual(
            transcript._tail_wait_s(False, "%1", time.time()), transcript._PANE_CHECK_S, places=2)
        self.assertEqual(transcript._tail_wait_s(True, "%1", time.time()), 1.0,
                         "a buffered think line keeps the prompt flush")

    def test_pane_check_deadline_shortens_the_wait(self):
        now = time.time()
        wait_s = transcript._tail_wait_s(False, "%1", now - (transcript._PANE_CHECK_S - 0.5))
        self.assertAlmostEqual(wait_s, 0.5, places=2)

    def test_formatter_reports_a_held_think_line(self):
        fmt = transcript.Formatter(width=100, colour=False)
        self.assertFalse(fmt.has_pending)
        fmt.feed("12:00:00 think | a preview")
        self.assertTrue(fmt.has_pending)
        fmt.feed("12:00:01 assistant | a preview that continues")
        self.assertFalse(fmt.has_pending)


# --------------------------------------------------------------------------- #
# hx:processes — routine poll in-process, and the frozen-pane regression
# --------------------------------------------------------------------------- #

def _write_ledger(hh: Path, records, name="processes.json"):
    (hh / name).write_text(json.dumps({"processes": records}), encoding="utf-8")


class LocalSnapshotTest(unittest.TestCase):

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.hh = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_fresh_ledgers_answer_routine_poll_with_zero_spawns(self):
        dead_pid = 999_999_999
        _write_ledger(self.hh, [
            {"id": "gateway", "pid": os.getpid(), "subsystem": "gateway",
             "health": "running", "alive": True},
            {"id": "ghost", "pid": dead_pid, "subsystem": "worker",
             "health": "running", "alive": True},
        ])
        calls = []

        def runner(argv, **kw):
            calls.append(argv)
            return 0, '{"processes": []}', ""

        snap = processes.collect_processes(self.hh, runner=runner, prefer_local=True)
        self.assertEqual(calls, [], "a routine poll must not spawn hermes ps")
        self.assertTrue(snap.get("local"))
        by_id = {p["id"]: p for p in snap["processes"]}
        self.assertTrue(by_id["gateway"]["alive"])
        self.assertFalse(by_id["ghost"]["alive"],
                         "a pid the kernel no longer has must not be shown as alive")
        self.assertEqual(snap["summary"]["total"], processes.compute_summary(
            snap["processes"])["total"])

    def test_missing_or_stale_ledgers_fall_back_to_the_authoritative_path(self):
        calls = []

        def runner(argv, **kw):
            calls.append(argv)
            return 0, json.dumps({"processes": [{"id": "gateway", "pid": 1,
                                                 "health": "running", "alive": True}],
                                  "summary": {}}), ""

        # No ledgers at all.
        processes.collect_processes(self.hh, runner=runner, prefer_local=True)
        self.assertEqual(len(calls), 1)

        # Present but stale.
        _write_ledger(self.hh, [{"id": "old", "pid": 1, "health": "running"}])
        old = time.time() - (processes.LOCAL_LEDGER_MAX_AGE_S + 60.0)
        os.utime(self.hh / "processes.json", (old, old))
        calls.clear()
        snap = processes.collect_processes(self.hh, runner=runner, prefer_local=True)
        self.assertEqual(len(calls), 1, "stale ledgers must not answer the poll")
        self.assertFalse(snap.get("local"))

    def test_authoritative_default_is_unchanged(self):
        """``--once``/``--json``/manual refresh keep using ``hermes ps --json``."""
        calls = []

        def runner(argv, **kw):
            calls.append(argv)
            return 0, json.dumps({"processes": [], "summary": {}}), ""

        processes.collect_processes(self.hh, runner=runner, hermes_bin="/usr/bin/hermes")
        self.assertEqual(calls, [["/usr/bin/hermes", "ps", "--json"]])


class RefreshFreezeTest(unittest.TestCase):
    """The frozen ``hx:processes`` pane: a lost refresh must not wedge the loop."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.hh = Path(self.tmp.name)
        self.gate = threading.Event()
        self.runner = tui.BackgroundTaskRunner(max_workers=2)
        self.ctrl = processes.ProcessesController(
            self.hh, runner=lambda argv, **kw: (0, '{"processes": [], "summary": {}}', ""),
            task_runner=self.runner,
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.gate.set()
        self.runner.shutdown(timeout_s=0.5)
        self.tmp.cleanup()

    def _occupy_refresh_slot(self):
        self.assertIsNotNone(
            self.runner.submit("refresh", lambda: self.gate.wait(10.0), kind="read"),
            "the slot must be occupied for this test",
        )

    def test_routine_refresh_in_flight_does_not_pin_the_fast_interval(self):
        self._occupy_refresh_slot()
        self.assertTrue(self.ctrl.has_pending_tasks())
        self.assertFalse(self.ctrl.has_pending_lifecycle(),
                         "a routine read is not a reader action")
        self.assertEqual(processes.compute_poll_interval(self.ctrl, visible=True),
                         processes.VISIBLE_POLL_S)
        self.assertEqual(processes.compute_poll_interval(self.ctrl, visible=False),
                         processes.HIDDEN_POLL_S)

    def test_lifecycle_actions_still_pin_the_fast_interval(self):
        self.ctrl.pending_confirm = ("stop", "gw:1", "Stop? [y/N]")
        self.assertEqual(processes.compute_poll_interval(self.ctrl, visible=False),
                         processes.PENDING_POLL_S)
        self.ctrl.pending_confirm = None
        self.ctrl._manual_refresh_pending = True
        self.assertEqual(processes.compute_poll_interval(self.ctrl, visible=True),
                         processes.PENDING_POLL_S)

    def test_dedupe_rejects_and_the_watchdog_forces_a_resubmit(self):
        self._occupy_refresh_slot()
        cadence = processes.RefreshCadence(watchdog_s=5.0)
        cadence.note_submitted(100.0)

        # Immediately after the submit the loop must not ask again.
        self.assertEqual(processes.refresh_decision(self.ctrl, cadence, 100.5, 2.0),
                         (False, False))
        # Due, but the task is young: request normally (dedupe will refuse).
        self.assertEqual(processes.refresh_decision(self.ctrl, cadence, 103.0, 2.0),
                         (True, False))
        self.assertFalse(self.ctrl.request_refresh(manual=False),
                         "dedupe must refuse a second routine refresh")
        # Past the watchdog the task is presumed lost: force through dedupe.
        self.assertEqual(processes.refresh_decision(self.ctrl, cadence, 106.0, 2.0),
                         (True, True))
        self.assertTrue(self.ctrl.request_refresh(manual=False, force=True),
                        "a lost refresh must be replaced, not waited on forever")

    def test_result_clears_the_in_flight_clock(self):
        cadence = processes.RefreshCadence(watchdog_s=5.0)
        cadence.note_submitted(100.0)
        self.assertTrue(cadence.stalled(106.0))
        cadence.note_result(106.0)
        self.assertFalse(cadence.stalled(107.0))
        self.assertFalse(cadence.due(107.0, 2.0), "a result resets the cadence")


class TestReviewRegressions(unittest.TestCase):
    """Deterministic regressions for independent review findings R1 and R2."""

    def test_run_watch_skips_reconcile_and_render_on_pure_idle_timer_wakes(self):
        """R1: pure idle timer wakes (no events, no running/pending workers) stay inside wait loop."""
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            key = "idle-test"
            reconcile_calls = 0
            render_calls = 0
            wait_calls = 0

            class _FakeWatcher:
                def __init__(self):
                    self.dirs = {}
                    self.files = {}
                    self.fired_fds = set()

                def sync(self, dirs, files):
                    pass

                def clear_fired(self):
                    self.fired_fds.clear()

                def wait(self, timeout):
                    nonlocal wait_calls
                    wait_calls += 1
                    if wait_calls >= 3:
                        raise KeyboardInterrupt
                    return False

                def drain(self):
                    pass

                def close(self):
                    pass

            def _fake_reconcile(k, workers, h):
                nonlocal reconcile_calls
                reconcile_calls += 1
                return {"session_id": "$1", "workers_window": "@1", "tabs": {}, "aux": {"mail": "@2", "processes": "@3"}}

            def _fake_render(*args, **kwargs):
                nonlocal render_calls
                render_calls += 1

            with (
                mock.patch.object(watch, "WatchSet", _FakeWatcher),
                mock.patch.object(watch, "reconcile_tabs", side_effect=_fake_reconcile),
                mock.patch.object(watch, "render_and_publish", side_effect=_fake_render),
                mock.patch.object(watch, "collect_paths", return_value=([], [])),
                mock.patch("hermes_tmux.state.load_workers", return_value=[]),
                mock.patch.object(watch.tmuxio, "server_pid", return_value=1234),
                mock.patch.object(watch.tmuxio, "session_alive", return_value=True),
                mock.patch.object(watch.tmuxio, "window_exists", return_value=True),
                mock.patch.object(watch.tmuxio, "list_panes", return_value=[{"ours": True}]),
                mock.patch.object(watch.tmuxio, "owns_window", return_value=False),
            ):
                rc = watch.run_watch(home=home, key=key)
            self.assertEqual(rc, 0)
            self.assertEqual(wait_calls, 3)
            self.assertEqual(reconcile_calls, 1, "pure idle wakes must not re-run reconcile_tabs")
            self.assertEqual(render_calls, 1, "pure idle wakes must not re-run render_and_publish")

    def test_collect_local_processes_marks_real_ledger_pids_alive_with_stats(self):
        """R2: real ledgers omit 'alive'; live PIDs must become alive=True with ps stats and fallback=False."""
        with TemporaryDirectory() as tmp:
            hh = Path(tmp)
            # Realistic spawn-ledger.json shape: NO 'alive' or 'status' field.
            ledger = [
                {"pid": os.getpid(), "subsystem": "gateway", "worker_id": "gw-live"},
                {"pid": 99999999, "subsystem": "worker", "worker_id": "w-dead"},
            ]
            (hh / "spawn-ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
            snap = processes.collect_local_processes(hh)
            self.assertIsNotNone(snap)
            self.assertFalse(snap["fallback"], "healthy local ledger read must not badge fallback")
            self.assertTrue(snap["local"])
            by_id = {p["id"]: p for p in snap["processes"]}
            live = by_id["gw-live"]
            dead = by_id["w-dead"]
            self.assertTrue(live["alive"], "live PID without ledger 'alive' field must be marked alive=True")
            self.assertEqual(live["health"], "healthy")
            self.assertIsNotNone(live["rss_bytes"])
            self.assertGreater(live["rss_bytes"], 0)
            self.assertIsNotNone(live["uptime_s"])
            self.assertFalse(dead["alive"])
            self.assertTrue(dead["stale"])


if __name__ == "__main__":
    unittest.main()
