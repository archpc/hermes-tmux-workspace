"""Unit tests for the dedicated Processes view, CLI wiring, and safe lifecycle gates."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from hermes_tmux import cli, labels, processes


_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def _sample_snapshot() -> dict:
    return {
        "generated_at": 1760000000.0,
        "host": "macbook.local",
        "hermes_home": "/tmp/hermes-home",
        "summary": {
            "total": 3,
            "alive": 2,
            "orphans": 1,
            "stale": 1,
            "unhealthy": 1,
            "release_drift": 1,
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
                "worker": "idle",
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
                "resolved_release": "v2026.11.1",
                "installed_release": "v2026.11.2",
                "release_drift": True,
                "descendants": [1002],
                "restart_history": [],
                "circuit_state": "closed",
                "restart_budget_remaining": 3,
                "outcome_uncertain": False,
                "objective_status": "active",
                "restart_eligible": True,
                "command": "hermes gateway run",
            },
            {
                "id": "wrk-alpha",
                "pid": 1002,
                "ppid": 1001,
                "pgid": 1001,
                "host": "macbook.local",
                "profile": "default",
                "hermes_home": "/tmp/hermes-home",
                "session": "sess-1",
                "worker": "running",
                "subsystem": "delegation",
                "lifecycle_policy": "ephemeral",
                "ownership_mode": "managed",
                "alive": True,
                "orphan": False,
                "stale": False,
                "stale_reason": "",
                "health": "healthy",
                "failure_reason": "",
                "cpu_percent": 18.4,
                "rss_bytes": 67108864,
                "uptime_s": 95.0,
                "resolved_release": "v2026.11.2",
                "installed_release": "v2026.11.2",
                "release_drift": False,
                "descendants": [],
                "restart_history": [],
                "circuit_state": "closed",
                "restart_budget_remaining": 2,
                "outcome_uncertain": True,
                "objective_status": "in_progress",
                "restart_eligible": False,
                "command": "hermes worker",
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
                "restart_history": [{"at": 1759999000}],
                "circuit_state": "open",
                "restart_budget_remaining": 0,
                "outcome_uncertain": False,
                "objective_status": "failed",
                "restart_eligible": False,
                "command": "hermes subagent",
            },
        ],
    }


class TestCollectProcesses(unittest.TestCase):
    def test_collect_uses_hermes_ps_json_and_sets_hermes_home(self):
        snap = _sample_snapshot()
        calls = []

        def fake_runner(argv, env=None, timeout=10.0):
            calls.append((argv, env))
            return (0, json.dumps(snap), "")

        with tempfile.TemporaryDirectory() as td:
            hh = Path(td)
            res = processes.collect_processes(hh, runner=fake_runner, hermes_bin="/usr/bin/hermes")

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["/usr/bin/hermes", "ps", "--json"])
        self.assertEqual(calls[0][1]["HERMES_HOME"], str(hh))
        self.assertEqual(res["summary"]["total"], 3)
        self.assertEqual(res["processes"][0]["id"], "gw-main")
        self.assertNotIn("fallback", res)

    def test_collect_falls_back_to_read_only_state_files(self):
        def failing_runner(argv, env=None, timeout=10.0):
            raise FileNotFoundError("hermes not found")

        with tempfile.TemporaryDirectory() as td:
            hh = Path(td)
            (hh / "cache").mkdir()
            (hh / "processes.json").write_text(json.dumps({
                "processes": [
                    {
                        "id": "proc-1",
                        "pid": 4100,
                        "subsystem": "worker",
                        "lifecycle_policy": "supervised",
                        "ownership_mode": "managed",
                        "alive": True,
                        "health": "healthy",
                    }
                ]
            }), encoding="utf-8")
            (hh / "cache" / "spawn-ledger.json").write_text(json.dumps([
                {
                    "id": "spawn-2",
                    "pid": 4200,
                    "ppid": 4100,
                    "alive": False,
                    "orphan": True,
                    "health": "unhealthy",
                }
            ]), encoding="utf-8")
            (hh / "gateway_state.json").write_text(json.dumps({
                "pid": 4000,
                "status": "running",
                "resolved_release": "v1",
                "installed_release": "v2",
            }), encoding="utf-8")

            res = processes.collect_processes(hh, runner=failing_runner)

        self.assertTrue(res["fallback"])
        self.assertEqual(set(res["fallback_sources"]), {"processes.json", "spawn-ledger.json", "gateway_state.json"})
        ids = {p["id"]: p for p in res["processes"]}
        self.assertIn("proc-1", ids)
        self.assertIn("spawn-2", ids)
        self.assertIn("gateway", ids)
        self.assertTrue(ids["gateway"]["release_drift"])
        self.assertEqual(res["summary"]["total"], 3)
        self.assertEqual(res["summary"]["alive"], 2)
        self.assertEqual(res["summary"]["orphans"], 1)
        self.assertEqual(res["summary"]["unhealthy"], 1)
        self.assertEqual(res["summary"]["release_drift"], 1)


class TestRenderProcesses(unittest.TestCase):
    def test_render_shows_all_required_fields_and_respects_width(self):
        snap = _sample_snapshot()
        out = processes.render_processes(snap, width=100, tree=False, orphans_only=False, selected_idx=0, colour=False)

        for expected in (
            "HERMES PROCESSES · macbook.local",
            "2 running · 1 orphan · 1 stale · 1 unhealthy · 1 drift",
            "  PROCESSES",
            "gw-main", "RUN ", "2.5% · 128M · 1h02m",
            "gateway · managed · pid 1001 · DRIFT v2026.11.1->v2026.11.2",
            "wrk-alpha", "18.4% · 64M · 1m",
            "delegation · managed · pid 1002 · uncertain · v2026.11.2",
            "orp-99", "ORPH", "0.0% · 1M · 1d00h",
            "ORPHAN", "STALE(heartbeat_timeout)", "FAIL(exit_137)",
        ):
            self.assertIn(expected, out)

        for forbidden in ("total:3", "pid:1001", "cpu:2.5%", "────"):
            self.assertNotIn(forbidden, out)

        for line in out.splitlines():
            self.assertEqual(line, line.rstrip(), f"Trailing whitespace on {line!r}")
            self.assertLessEqual(labels.cell_width(line), 100, f"Line exceeded width 100: {line!r}")

    def test_render_tree_and_orphans_and_colour(self):
        snap = _sample_snapshot()
        tree_out = processes.render_processes(snap, width=100, tree=True, colour=False, ascii_mode=False)
        self.assertIn("macbook.local · tree", tree_out)
        self.assertIn("└─ ", tree_out)
        # wrk-alpha (ppid 1001) should appear right after gw-main (pid 1001)
        self.assertLess(tree_out.index("gw-main"), tree_out.index("wrk-alpha"))

        orphan_out = processes.render_processes(snap, width=100, orphans_only=True, colour=False)
        self.assertIn("macbook.local · orphans", orphan_out)
        self.assertIn("orp-99", orphan_out)
        self.assertNotIn("gw-main", orphan_out)
        self.assertNotIn("wrk-alpha", orphan_out)

        coloured = processes.render_processes(snap, width=90, tree=True, colour=True)
        self.assertIn("\x1b[", coloured)
        for line in coloured.splitlines():
            plain = _SGR_RE.sub("", line)
            self.assertLessEqual(labels.cell_width(plain), 90)


class TestInteractiveControllerAndGates(unittest.TestCase):
    def test_input_parser_preserves_case_and_arrows(self):
        p = processes.ProcessInputParser()
        keys = p.feed(b"jk\x1b[A\x1b[BrR\r")
        self.assertEqual(keys, ["j", "k", "up", "down", "r", "R", "enter"])

    def test_navigation_toggles_and_inspect(self):
        snap = _sample_snapshot()
        invoked = []

        def fake_runner(argv, env=None, timeout=10.0):
            invoked.append(argv)
            if argv[1:3] == ["ps", "--json"]:
                return (0, json.dumps(snap), "")
            if argv[1:3] == ["inspect", "wrk-alpha"]:
                return (0, "ID: wrk-alpha\nPID: 1002\nHEALTH: healthy", "")
            return (1, "", "unexpected")

        ctrl = processes.ProcessesController(runner=fake_runner, hermes_bin="hermes")
        ctrl.refresh()
        self.assertEqual(ctrl.selected_process()["id"], "gw-main")

        ctrl.handle_key("j")
        self.assertEqual(ctrl.selected_process()["id"], "wrk-alpha")

        ctrl.handle_key("i")
        self.assertIn("ID: wrk-alpha", ctrl.inspect_text)
        # q closes inspect overlay instead of quitting
        ctrl.handle_key("q")
        self.assertEqual(ctrl.inspect_text, "")
        self.assertFalse(ctrl.quit_requested)

        ctrl.handle_key("t")
        self.assertTrue(ctrl.tree)
        ctrl.handle_key("o")
        self.assertTrue(ctrl.orphans_only)
        self.assertEqual(ctrl.selected_process()["id"], "orp-99")

        ctrl.handle_key("q")
        self.assertTrue(ctrl.quit_requested)

    def test_stop_restart_and_reap_require_explicit_confirmation(self):
        snap = _sample_snapshot()
        invoked = []

        def fake_runner(argv, env=None, timeout=10.0):
            invoked.append(argv)
            if argv[1:3] == ["ps", "--json"]:
                return (0, json.dumps(snap), "")
            if argv[1:] == ["stop", "gw-main"]:
                return (0, "stopped gw-main", "")
            if argv[1:] == ["restart", "gw-main"]:
                return (0, "restarted gw-main", "")
            if argv[1:] == ["reap"]:
                return (0, "would reap 1 orphan: orp-99", "")
            if argv[1:] == ["reap", "--apply"]:
                return (0, "reaped 1 orphan", "")
            return (1, "", "unexpected")

        with mock.patch("os.kill", side_effect=AssertionError("os.kill must never be called")):
            ctrl = processes.ProcessesController(runner=fake_runner, hermes_bin="hermes")
            ctrl.refresh()

            # 1. Stop: 's' -> prompt, 'n' -> cancelled (no stop call)
            ctrl.handle_key("s")
            self.assertIsNotNone(ctrl.pending_confirm)
            self.assertIn("Stop gw-main", ctrl.pending_confirm[2])
            ctrl.handle_key("n")
            self.assertIsNone(ctrl.pending_confirm)
            self.assertNotIn(["hermes", "stop", "gw-main"], invoked)

            # 's' -> 'y' -> executes hermes stop gw-main
            ctrl.handle_key("s")
            ctrl.handle_key("y")
            self.assertIn(["hermes", "stop", "gw-main"], invoked)
            self.assertIn("stopped gw-main", ctrl.status_message)

            # 2. Restart: 'R' -> 'n' cancels; 'R' -> 'y' executes
            ctrl.handle_key("R")
            self.assertIn("Restart gw-main", ctrl.pending_confirm[2])
            ctrl.handle_key("n")
            self.assertNotIn(["hermes", "restart", "gw-main"], invoked)

            ctrl.handle_key("R")
            ctrl.handle_key("y")
            self.assertIn(["hermes", "restart", "gw-main"], invoked)

            # 3. Reap: 'x' runs dry-run FIRST, then 'n' skips --apply, 'y' runs --apply
            ctrl.handle_key("x")
            self.assertIn(["hermes", "reap"], invoked)
            self.assertNotIn(["hermes", "reap", "--apply"], invoked)
            self.assertIn("would reap 1 orphan", ctrl.status_message)
            ctrl.handle_key("n")
            self.assertNotIn(["hermes", "reap", "--apply"], invoked)

            ctrl.handle_key("x")
            ctrl.handle_key("y")
            self.assertIn(["hermes", "reap", "--apply"], invoked)
            self.assertIn("reaped 1 orphan", ctrl.status_message)


class TestProcessesCLI(unittest.TestCase):
    def test_cli_json_and_once_flags(self):
        snap = _sample_snapshot()
        buf = io.StringIO()
        with mock.patch("hermes_tmux.processes.collect_processes", return_value=snap):
            with redirect_stdout(buf):
                rc = cli.main(["processes", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["summary"]["total"], 3)

        buf2 = io.StringIO()
        with mock.patch("hermes_tmux.processes.collect_processes", return_value=snap):
            with redirect_stdout(buf2):
                rc2 = cli.main(["processes", "--once", "--tree", "--orphans"])
        self.assertEqual(rc2, 0)
        out2 = buf2.getvalue()
        self.assertIn("HERMES PROCESSES", out2)
        self.assertIn("macbook.local · tree", out2)
        self.assertIn("orp-99", out2)
        self.assertNotIn("gw-main", out2)

    def test_cli_processes_outside_tmux_degrades_safely(self):
        buf = io.StringIO()
        with mock.patch("hermes_tmux.gate.enabled", return_value=True), \
             mock.patch("hermes_tmux.tmuxio.in_tmux", return_value=False):
            with redirect_stdout(buf):
                rc = cli.main(["processes"])
        self.assertEqual(rc, 0)
        self.assertIn("not inside tmux", buf.getvalue())

    def test_cli_processes_inside_tmux_focuses_hx_processes(self):
        with mock.patch("hermes_tmux.gate.enabled", return_value=True), \
             mock.patch("hermes_tmux.tmuxio.in_tmux", return_value=True), \
             mock.patch("hermes_tmux.tmuxio.session_key", return_value="k-1"), \
             mock.patch("hermes_tmux.cli._ensure_state_dir"), \
             mock.patch("hermes_tmux.watch.read_layout", return_value={"session_id": "$1", "workers_window": "@1"}), \
             mock.patch("hermes_tmux.tmuxio.session_alive", return_value=True), \
             mock.patch("hermes_tmux.cli.ensure_aux_window", return_value=("@9", "opened")) as ensure_mock:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["processes"])
        self.assertEqual(rc, 0)
        self.assertIn("opened hx:processes", buf.getvalue())
        ensure_mock.assert_called_once_with("k-1", "$1", "processes", focus=True, after_window="@1")

    def test_aux_command_for_processes_runs_tui(self):
        _cwd, cmd = cli._aux_command("processes", "/bin/zsh")
        self.assertIn("-m hermes_tmux processes --tui", cmd)

    def test_adaptive_polling_intervals_and_manual_refresh(self):
        ctrl = processes.ProcessesController(runner=lambda argv, **kw: (0, '{"summary": {}, "processes": []}', ""))
        self.assertEqual(processes.compute_poll_interval(ctrl, visible=True), 2.0)
        self.assertEqual(processes.compute_poll_interval(ctrl, visible=False), 10.0)
        ctrl.pending_confirm = ("stop", "gw:1", "Stop? [y/N]")
        self.assertEqual(processes.compute_poll_interval(ctrl, visible=True), 0.5)
        self.assertEqual(processes.compute_poll_interval(ctrl, visible=False), 0.5)
        ctrl.pending_confirm = None
        calls = []
        ctrl.runner = lambda argv, **kw: (calls.append(argv), (0, '{"summary": {}, "processes": []}', ""))[1]
        ctrl.handle_key("r")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
