"""Comprehensive offline regression tests for hx:processes pilot adoption of hermes_tmux.tui."""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_tmux import processes, tui

_ANSI_ANY_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[\]PX^_][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?|\x1b[\x20-\x7e]?")


def _strip_ansi(text: str) -> str:
    return _ANSI_ANY_RE.sub("", text)


def _make_proc(
    proc_id: str,
    *,
    pid: int = 1000,
    ppid: int = 1,
    alive: bool = True,
    health: str = "healthy",
    orphan: bool = False,
    stale: bool = False,
    subsystem: str = "worker",
    ownership_mode: str = "managed",
    lifecycle_policy: str = "supervised",
    session: str = "",
    command: str = "hermes worker",
    **extra,
) -> dict:
    rec = {
        "id": proc_id,
        "pid": pid,
        "ppid": ppid,
        "pgid": pid,
        "host": "test-host",
        "profile": "default",
        "hermes_home": "/tmp/hermes-test",
        "session": session,
        "worker": "running" if alive else "stopped",
        "subsystem": subsystem,
        "lifecycle_policy": lifecycle_policy,
        "ownership_mode": ownership_mode,
        "alive": alive,
        "orphan": orphan,
        "stale": stale,
        "stale_reason": extra.pop("stale_reason", ""),
        "health": health,
        "failure_reason": extra.pop("failure_reason", ""),
        "cpu_percent": 1.5,
        "rss_bytes": 32 * 1024 * 1024,
        "uptime_s": 120.0,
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
        "command": command,
    }
    rec.update(extra)
    return rec


class TestResponsiveAndNarrowLayouts(unittest.TestCase):
    def test_resize_geometries_never_overflow_width_or_height(self):
        procs = [
            _make_proc("gw-main", pid=100, subsystem="gateway", session="s-1"),
            _make_proc("wrk-alpha", pid=101, ppid=100, subsystem="delegation"),
            _make_proc("orp-99", pid=200, alive=False, orphan=True, stale=True, health="unhealthy"),
        ]
        snap = {
            "host": "macbook.local",
            "hermes_home": "/Users/test/.hermes",
            "summary": processes.compute_summary(procs),
            "processes": procs,
        }

        for width, height in ((40, 15), (80, 24), (120, 35), (160, 45)):
            for colour in (False, True):
                out = processes.render_processes(
                    snap,
                    width=width,
                    height=height,
                    selected_idx=0,
                    colour=colour,
                    controls=True,
                )
                lines = out.split("\n")
                self.assertEqual(len(lines), height, f"height mismatch for {width}x{height} colour={colour}")
                for ln in lines:
                    self.assertLessEqual(
                        tui.visible_width(ln),
                        width,
                        f"line overflowed {width} cols: {ln!r}",
                    )
                plain = _strip_ansi(out)
                self.assertIn("gw-main", plain)
                self.assertIn("RUN", plain)

    def test_narrow_40x15_keeps_cursor_glyph_state_and_id_legible(self):
        procs = [_make_proc("gw-main", pid=1001, health="healthy")]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        out = processes.render_processes(snap, width=40, height=15, selected_idx=0, colour=False, ascii_mode=False)
        self.assertIn("▸", out)
        self.assertIn("●", out)
        self.assertIn("RUN", out)
        self.assertIn("gw-main", out)

        out_ascii = processes.render_processes(snap, width=40, height=15, selected_idx=0, colour=False, ascii_mode=True)
        self.assertIn(">", out_ascii)
        self.assertIn("*", out_ascii)
        self.assertIn("RUN", out_ascii)
        self.assertIn("gw-main", out_ascii)

    def test_split_inspector_renders_at_width_115_and_above(self):
        procs = [
            _make_proc(
                "gw-main",
                pid=1001,
                ppid=1,
                pgid=1001,
                subsystem="gateway",
                ownership_mode="managed",
                lifecycle_policy="supervised",
                session="sess-abc",
                session_title="Main Gateway Session",
                command="hermes gateway run --port 8080",
            )
        ]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}

        wide = processes.render_processes(snap, width=120, height=35, selected_idx=0, colour=False)
        self.assertIn("Inspector: gw-main", wide)
        self.assertIn("1001 / 1 / 1001", wide)
        self.assertIn("Main Gateway Session (sess-abc)", wide)
        self.assertIn("hermes gateway run --port 8080", wide)

        narrow = processes.render_processes(snap, width=114, height=35, selected_idx=0, colour=False)
        self.assertNotIn("Inspector: gw-main", narrow)


class TestUnicodeWidthAndSelectionHighlight(unittest.TestCase):
    def test_cjk_and_emoji_respect_exact_cell_width(self):
        procs = [
            _make_proc(
                "日本語ワーカー🚀",
                pid=505,
                session="sess-jp",
                session_title="セッションタイトルテスト",
                command="hermes run --name テストコマンド実行中",
            )
        ]
        snap = {"host": "ホスト名", "summary": processes.compute_summary(procs), "processes": procs}
        for w in (40, 80, 120):
            out = processes.render_processes(snap, width=w, height=20, selected_idx=0, colour=True)
            for ln in out.splitlines():
                self.assertLessEqual(tui.visible_width(ln), w, f"Unicode width overflow at {w}: {ln!r}")

    def test_selected_row_uses_palette_selected_bg_238_not_reverse_1_7(self):
        procs = [_make_proc("gw-main", pid=1001), _make_proc("wrk-2", pid=1002)]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        out = processes.render_processes(snap, width=100, height=20, selected_idx=0, colour=True)
        self.assertIn("48;5;238", out)
        self.assertNotIn("\x1b[1;7m", out)


class TestHostileEscapeSanitization(unittest.TestCase):
    def test_hostile_escapes_and_bidi_stripped_from_all_fields(self):
        csi = "\x1b[2J\x1b[31m"
        osc = "\x1b]0;PWNED\x07"
        osc_st = "\x1b]8;;https://evil.example\x1b\\link\x1b]8;;\x1b\\"
        bidi = "\u202e"
        c0 = "\x00\x07\x08"

        poisoned = _make_proc(
            f"{csi}proc-bad{osc}",
            pid=999,
            host=f"{osc}evil-host{bidi}",
            hermes_home=f"/tmp/{csi}home",
            subsystem=f"sub{osc_st}",
            lifecycle_policy=f"pol{bidi}",
            ownership_mode=f"own{c0}",
            health=f"healthy{csi}",
            session=f"sess{osc}",
            session_title=f"Title{csi}{bidi}",
            worker=f"wrk{osc}",
            objective_status=f"obj{csi}",
            stale=True,
            stale_reason=f"reason{osc}",
            failure_reason=f"fail{csi}{bidi}",
            resolved_release=f"v1{osc}",
            installed_release=f"v2{csi}",
            release_drift=True,
            command=f"cmd {osc} --flag {bidi}",
            profile=f"prof{csi}",
        )
        snap = {
            "host": f"host{osc}{csi}",
            "hermes_home": f"/home/{bidi}user",
            "summary": processes.compute_summary([poisoned]),
            "processes": [poisoned],
        }

        out = processes.render_processes(
            snap,
            width=140,
            height=30,
            colour=False,
            status_message=f"status {csi}{osc}{bidi}",
            inspect_text="",
        )
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertNotIn("\u202e", out)
        self.assertNotIn("\x00", out)
        self.assertIn("proc-bad", out)

        out_inspect = processes.render_processes(
            snap,
            width=100,
            height=25,
            colour=False,
            inspect_text=f"LINE1 {csi}\nLINE2 {osc}{bidi}",
        )
        self.assertNotIn("\x1b", out_inspect)
        self.assertNotIn("\u202e", out_inspect)
        self.assertIn("LINE1", out_inspect)
        self.assertIn("LINE2", out_inspect)


class TestNavigationViewportFilteringAndHelp(unittest.TestCase):
    def _many_procs_ctrl(self, count: int = 30) -> processes.ProcessesController:
        procs = []
        for i in range(count):
            health = "exited" if i % 5 == 0 else "healthy"
            alive = health != "exited"
            procs.append(
                _make_proc(
                    f"proc-{i:02d}",
                    pid=2000 + i,
                    alive=alive,
                    health=health,
                    subsystem="gateway" if i == 0 else "worker",
                    command=f"hermes task-{i:02d}",
                )
            )
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        ctrl = processes.ProcessesController(
            runner=lambda argv, **kw: (0, json.dumps(snap), "")
            if argv[1:3] == ["ps", "--json"]
            else (0, "INSPECT LINE 0\nINSPECT LINE 1\nINSPECT LINE 2", "")
        )
        ctrl.refresh()
        return ctrl

    def test_viewport_scrolls_selected_into_view_and_navigation_keys(self):
        ctrl = self._many_procs_ctrl(30)
        # Render at height=16 so viewport height is small (~4-5 rows)
        frame_top = ctrl.render(width=90, height=16)
        self.assertIn("proc-00", frame_top)
        self.assertNotIn("proc-29", frame_top)

        # Jump to bottom with G
        ctrl.handle_key("G")
        self.assertEqual(ctrl.selected_process()["id"], "proc-29")
        frame_bot = ctrl.render(width=90, height=16)
        self.assertIn("proc-29", frame_bot)
        self.assertNotIn("proc-00", frame_bot)

        # Jump to top with g
        ctrl.handle_key("g")
        self.assertEqual(ctrl.selected_process()["id"], "proc-00")

        # Page down / up
        ctrl.handle_key("ctrl-d")
        self.assertGreater(ctrl.selected_idx, 0)
        idx_after_pgdn = ctrl.selected_idx
        ctrl.handle_key("pgup")
        self.assertLess(ctrl.selected_idx, idx_after_pgdn)

    def test_live_filter_minibuffer_and_hide_exited(self):
        ctrl = self._many_procs_ctrl(10)
        # Toggle hide_exited with 'e'
        self.assertEqual(len(ctrl.visible_processes()), 10)
        ctrl.handle_key("e")
        self.assertTrue(ctrl.hide_exited)
        self.assertEqual(len(ctrl.visible_processes()), 8)  # proc-00 and proc-05 exited
        ctrl.handle_key("e")
        self.assertEqual(len(ctrl.visible_processes()), 10)

        # Live filter with '/'
        ctrl.handle_key("/")
        self.assertTrue(ctrl.filter_active)
        for ch in "task-07":
            ctrl.handle_key(ch)
        self.assertEqual(len(ctrl.visible_processes()), 1)
        self.assertEqual(ctrl.selected_process()["id"], "proc-07")

        # Render shows minibuffer with '/'
        frame = ctrl.render(width=90, height=20)
        self.assertIn("/ task-07", frame)

        # Enter commits filter
        ctrl.handle_key("enter")
        self.assertFalse(ctrl.filter_active)
        self.assertEqual(ctrl.filter_text, "task-07")
        self.assertEqual(len(ctrl.visible_processes()), 1)

        # Esc clears committed filter
        ctrl.handle_key("esc")
        self.assertEqual(ctrl.filter_text, "")
        self.assertEqual(len(ctrl.visible_processes()), 10)

    def test_help_overlay_toggle_and_close(self):
        ctrl = self._many_procs_ctrl(3)
        ctrl.handle_key("?")
        self.assertTrue(ctrl.help_open)
        frame = ctrl.render(width=90, height=25)
        self.assertIn("HX:PROCESSES KEYBINDINGS", frame)
        self.assertIn("Live filter", frame)

        ctrl.handle_key("esc")
        self.assertFalse(ctrl.help_open)


class TestVerifiedSessionTitles(unittest.TestCase):
    def test_sqlite_ro_lookup_caches_and_never_invents_titles(self):
        processes._SESSION_TITLE_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            hh = Path(td)
            db_path = hh / "state.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, title_source TEXT, display_name TEXT)"
            )
            conn.execute(
                "INSERT INTO sessions VALUES ('s-1', 'Verified Title', 'auto', 'Fallback')"
            )
            conn.execute(
                "INSERT INTO sessions VALUES ('s-2', '', 'display', 'Display Only')"
            )
            conn.commit()
            conn.close()

            snap = {
                "processes": [
                    _make_proc("p1", pid=1, session="s-1"),
                    _make_proc("p2", pid=2, session="s-2"),
                    _make_proc("p3", pid=3, session="s-missing"),
                ]
            }

            def runner(argv, **kw):
                return (0, json.dumps(snap), "")

            res1 = processes.collect_processes(hh, runner=runner)
            by_id = {p["id"]: p for p in res1["processes"]}
            self.assertEqual(by_id["p1"]["session_title"], "Verified Title")
            self.assertEqual(by_id["p1"]["session_title_source"], "auto")
            self.assertEqual(by_id["p2"]["session_title"], "Display Only")
            self.assertEqual(by_id["p3"]["session_title"], "")

            # Verify cache hit: sqlite3.connect should NOT be called on second collect if mtime/size unchanged
            with mock.patch("sqlite3.connect", side_effect=AssertionError("should use cache")):
                res2 = processes.collect_processes(hh, runner=runner)
            self.assertEqual(res2["processes"][0]["session_title"], "Verified Title")

    def test_missing_or_corrupt_state_db_never_raises(self):
        processes._SESSION_TITLE_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            hh = Path(td)
            # Missing DB
            self.assertEqual(processes.lookup_session_titles(hh, ["s-1"]), {})

            # Corrupt DB
            (hh / "state.db").write_text("not a sqlite db", encoding="utf-8")
            self.assertEqual(processes.lookup_session_titles(hh, ["s-1"]), {})


class TestSemanticStatesAndSummary(unittest.TestCase):
    def test_all_eight_semantic_states_and_summary_counts(self):
        procs = [
            _make_proc("p-run", pid=1, alive=True, health="running"),
            _make_proc("p-strt", pid=2, alive=True, health="starting"),
            _make_proc("p-drn", pid=3, alive=True, health="draining"),
            _make_proc("p-stal", pid=4, alive=True, stale=True, health="healthy"),
            _make_proc("p-orph", pid=5, alive=False, orphan=True, health="unhealthy"),
            _make_proc("p-unhl", pid=6, alive=False, health="crashed"),
            _make_proc("p-exit", pid=7, alive=False, health="exited"),
            _make_proc("p-done", pid=8, alive=False, health="completed"),
            _make_proc("p-unkn", pid=9, alive=False, health="unknown"),
        ]
        summary = processes.compute_summary(procs)
        self.assertEqual(summary["total"], 9)
        self.assertEqual(summary["alive"], 4)
        self.assertEqual(summary["orphans"], 1)
        self.assertEqual(summary["stale"], 1)
        self.assertEqual(summary["starting"], 1)
        self.assertEqual(summary["draining"], 1)
        self.assertEqual(summary["exited"], 2)
        # p-orph (health=unhealthy) + p-unhl (health=crashed) = 2; p-exit, p-done, and p-unkn MUST NOT increment unhealthy!
        self.assertEqual(summary["unhealthy"], 2)

        snap = {"host": "h", "summary": summary, "processes": procs}
        out = processes.render_processes(snap, width=100, height=30, colour=False, ascii_mode=False)
        for label in ("RUN ", "STRT", "DRN ", "STAL", "ORPH", "UNHL", "EXIT", "UNKN"):
            self.assertIn(label, out)
        for glyph in ("●", "◌", "◔", "◐", "▲", "✗", "○", "·"):
            self.assertIn(glyph, out)


class TestAdaptivePollingAndFrameDiffer(unittest.TestCase):
    def test_adaptive_poller_and_tmux_visibility(self):
        poller = tui.AdaptivePoller(
            pending_s=0.5,
            visible_active_s=2.0,
            visible_idle_s=5.0,
            idle_after_s=15.0,
            hidden_s=10.0,
            now=100.0,
        )
        self.assertEqual(poller.interval(visible=True, now=105.0), 2.0)
        self.assertEqual(poller.interval(visible=True, now=116.0), 5.0)
        self.assertEqual(poller.interval(visible=False, now=105.0), 10.0)
        poller.mark_pending(now=116.0)
        self.assertEqual(poller.interval(visible=True, now=116.5), 0.5)
        self.assertEqual(poller.interval(visible=False, now=116.5), 10.0)

        self.assertTrue(
            tui.is_tmux_pane_visible(
                "%1",
                environ={"TMUX": "/tmp/tmux", "TMUX_PANE": "%1"},
                runner=lambda *a: (0, "1 1\n"),
            )
        )
        self.assertFalse(
            tui.is_tmux_pane_visible(
                "%1",
                environ={"TMUX": "/tmp/tmux", "TMUX_PANE": "%1"},
                runner=lambda *a: (0, "0 1\n"),
            )
        )

    def test_frame_differ_skips_identical_frames(self):
        differ = tui.FrameDiffer()
        buf = io.StringIO()
        self.assertTrue(differ.render("frame-a", 80, 24, stream=buf, clear_screen=False))
        first_len = len(buf.getvalue())
        self.assertFalse(differ.render("frame-a", 80, 24, stream=buf, clear_screen=False))
        self.assertEqual(len(buf.getvalue()), first_len)
        self.assertTrue(differ.render("frame-b", 80, 24, stream=buf, clear_screen=False))
        self.assertGreater(len(buf.getvalue()), first_len)


class TestHxmailHxAgentsVisualParity(unittest.TestCase):
    def test_single_line_title_clean_section_header_and_bracketless_hints(self):
        procs = [
            _make_proc("gw-main", pid=1001, session="s-1", session_title="Gateway Main"),
            _make_proc("wrk-2", pid=1002, stale=True, stale_reason="silent"),
        ]
        snap = {"host": "macbook.local", "summary": processes.compute_summary(procs), "processes": procs}
        out = processes.render_processes(
            snap, width=100, height=18, selected_idx=0, colour=False, controls=True, ascii_mode=False
        )
        lines = out.split("\n")
        self.assertEqual(len(lines), 18)
        # Line 0: single-line title bar
        self.assertIn("HERMES PROCESSES · macbook.local", lines[0])
        self.assertIn("2 running · 1 stale", lines[0])
        # Line 1: blank; Line 2: clean section header (no count, no rule)
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "  PROCESSES")
        self.assertNotIn("────", out)
        # Line -2: bracketless hints with 1/2 position counter
        self.assertTrue(lines[-2].startswith(" j/k select  / filter"))
        self.assertNotIn("[j/k]", lines[-2])
        self.assertTrue(lines[-2].endswith("1/2"))
        # Line -1: reserved blank minibuffer when idle
        self.assertEqual(lines[-1], "")

    def test_minibuffer_filter_cursor_confirm_no_dup_and_flash_notice_never_shift_body(self):
        procs = [_make_proc("gw-main", pid=1001), _make_proc("wrk-2", pid=1002)]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        ctrl = processes.ProcessesController(
            runner=lambda argv, **kw: (0, json.dumps(snap), "")
            if argv[1:3] == ["ps", "--json"]
            else (0, "stopped gw-main", "")
        )
        ctrl.refresh()

        idle_lines = ctrl.render(width=90, height=16, colour=True).split("\n")
        self.assertEqual(len(idle_lines), 16)

        # Filtering shows blue ▏ cursor in reserved last line
        ctrl.handle_key("/")
        ctrl.handle_key("g")
        filt_lines = ctrl.render(width=90, height=16, colour=True).split("\n")
        self.assertEqual(len(filt_lines), 16)
        self.assertIn("\x1b[38;5;39m▏\x1b[0m", filt_lines[-1])
        self.assertEqual(idle_lines[1:3], filt_lines[1:3])

        # Escape filter, trigger stop confirm -> no duplicate [y/N]
        ctrl.handle_key("esc")
        ctrl.handle_key("s")
        conf_lines = ctrl.render(width=90, height=16, colour=False).split("\n")
        self.assertEqual(len(conf_lines), 16)
        self.assertIn("[y/N]", conf_lines[-1])
        self.assertEqual(conf_lines[-1].count("[y/N]"), 1)

        # Confirm yes -> ✓ flash notice in reserved last line
        ctrl.handle_key("y")
        flash_lines = ctrl.render(width=90, height=16, colour=False).split("\n")
        self.assertEqual(len(flash_lines), 16)
        self.assertIn("✓", flash_lines[-1])

    def test_selected_bg_survives_inner_resets_and_line2_is_dim_244(self):
        procs = [_make_proc("gw-main", pid=1001, subsystem="gateway")]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        out = processes.render_processes(snap, width=100, height=14, selected_idx=0, colour=True)
        lines = out.split("\n")
        # Row line 1 is at index 3 (title, blank, PROCESSES, row_line_1)
        self.assertIn("\x1b[0;48;5;238m", lines[3])
        # Row line 2 is at index 4 and must be styled dim 244
        self.assertIn("\x1b[38;5;244m", lines[4])

    def test_inspect_sheet_uses_prose_rule_and_mouse_wheel_navigates(self):
        procs = [_make_proc("gw-main", pid=1001), _make_proc("wrk-2", pid=1002)]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        out = processes.render_processes(
            snap, width=90, height=14, colour=False, ascii_mode=False, inspect_text="Line A\nLine B"
        )
        self.assertIn(" │ Line A", out)
        self.assertIn(" │ Line B", out)

        parser = processes.ProcessInputParser()
        # SGR mouse wheel down (btn 65) -> j, wheel up (btn 64) -> k
        keys = parser.feed(b"\x1b[<65;10;5M\x1b[<64;10;5M")
        self.assertEqual(keys, ["j", "k"])

    def test_exact_viewport_slicing_keeps_selected_visible_with_wrapped_rows(self):
        procs = [
            _make_proc(
                f"proc-{i:02d}",
                pid=3000 + i,
                stale=True,
                stale_reason="very_long_stale_reason_that_wraps_line_two_onto_extra_lines",
                failure_reason="another_long_failure_reason_for_wrapping",
            )
            for i in range(12)
        ]
        snap = {"host": "h", "summary": processes.compute_summary(procs), "processes": procs}
        for sel in (0, 5, 11):
            out = processes.render_processes(
                snap, width=70, height=12, selected_idx=sel, colour=False, controls=True
            )
            self.assertEqual(len(out.split("\n")), 12)
            self.assertIn(f"proc-{sel:02d}", out)


if __name__ == "__main__":
    unittest.main()
