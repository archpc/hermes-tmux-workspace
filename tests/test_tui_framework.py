"""Comprehensive unit tests for the zero-dependency hermes_tmux.tui framework."""

from __future__ import annotations

import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes_tmux import tui
from hermes_tmux.tui import chrome, components, input as tui_input, runtime, sanitize, tokens, width


class _FakeTTY(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class TestTokens(unittest.TestCase):
    def test_contract_version_and_palette(self) -> None:
        self.assertEqual(tui.TUI_CONTRACT_VERSION, "1.0.0")
        p = tokens.PALETTE
        self.assertIsNone(p.primary)
        self.assertEqual(p.dim, 244)
        self.assertEqual(p.grey, 240)
        self.assertEqual(p.blue, 39)
        self.assertEqual(p.green, 114)
        self.assertEqual(p.amber, 214)
        self.assertEqual(p.red, 203)
        self.assertEqual(p.selected_bg, 238)

    def test_semantic_states_exact(self) -> None:
        expected = {
            "healthy": ("\u25cf", "*", 114, "RUN "),
            "starting": ("\u25cc", "+", 39, "STRT"),
            "draining": ("\u25d4", "~", 214, "DRN "),
            "stale": ("\u25d0", "~", 214, "STAL"),
            "orphan": ("\u25b2", "!", 214, "ORPH"),
            "unhealthy": ("\u2717", "x", 203, "UNHL"),
            "exited": ("\u25cb", "o", 244, "EXIT"),
            "unknown": ("\u00b7", ".", 244, "UNKN"),
        }
        self.assertEqual(set(tokens.STATES.keys()), set(expected.keys()))
        for name, (ug, ag, col, lbl) in expected.items():
            tok = tokens.STATES[name]
            self.assertEqual(tok.unicode_glyph, ug)
            self.assertEqual(tok.ascii_glyph, ag)
            self.assertEqual(tok.color_index, col)
            self.assertEqual(tok.label, lbl)
            self.assertEqual(tok.glyph(False), ug)
            self.assertEqual(tok.glyph(True), ag)

    def test_resolve_state_aliases(self) -> None:
        self.assertEqual(tokens.resolve_state("RUN").name, "healthy")
        self.assertEqual(tokens.resolve_state("running").name, "healthy")
        self.assertEqual(tokens.resolve_state("failed").name, "unhealthy")
        self.assertEqual(tokens.resolve_state("done").name, "exited")
        self.assertEqual(tokens.resolve_state("stalled").name, "stale")
        self.assertEqual(tokens.resolve_state("bogus").name, "unknown")
        self.assertEqual(tokens.resolve_state(None).name, "unknown")

    def test_ascii_mode_does_not_disable_color(self) -> None:
        env = {"HERMES_TMUX_ASCII": "1", "LANG": "en_US.UTF-8"}
        self.assertTrue(tokens.ascii_enabled(environ=env))
        self.assertTrue(tokens.color_enabled(environ=env))
        self.assertTrue(tokens.color_enabled(environ=env, stream=_FakeTTY(True)))

    def test_color_disabled_only_by_no_color_dumb_or_non_tty(self) -> None:
        self.assertFalse(tokens.color_enabled(environ={"NO_COLOR": "1"}))
        self.assertFalse(tokens.color_enabled(environ={"TERM": "dumb"}))
        self.assertFalse(tokens.color_enabled(environ={}, no_color=True))
        self.assertFalse(tokens.color_enabled(environ={}, stream=_FakeTTY(False)))
        self.assertTrue(tokens.color_enabled(environ={"NO_COLOR": ""}))

    def test_sgr_and_load_contract_tokens(self) -> None:
        styled = tokens.sgr("ok", fg=114, bold=True)
        self.assertEqual(styled, "\033[1;38;5;114mok\033[0m")
        self.assertEqual(tokens.sgr("ok", fg=114, enabled=False), "ok")
        self.assertEqual(tokens.sgr("", fg=114, enabled=True), "")

        data = tokens.load_contract_tokens()
        self.assertEqual(data["schema_version"], "1.0.0")
        self.assertEqual(data["palette"]["green"], 114)
        self.assertIn("healthy", data["states"])

        contract_file = Path(__file__).resolve().parents[1] / "contracts" / "tui-tokens.v1.json"
        file_data = tokens.load_contract_tokens(contract_file)
        self.assertEqual(
            file_data["interaction"],
            {
                "ack_budget_ms": 50,
                "max_concurrent_tasks": 2,
                "allow_concurrent_mutations": False,
            },
        )

        self.assertEqual(tokens.glyphs(False).input_cursor, "\u258f")
        self.assertEqual(tokens.glyphs(True).input_cursor, "|")
        self.assertEqual(tokens.glyphs(False).mid_dot, "\u00b7")
        self.assertEqual(tokens.glyphs(True).mid_dot, "|")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tokens.json"
            p.write_text(json.dumps({"custom": 42}), encoding="utf-8")
            merged = tokens.load_contract_tokens(p)
            self.assertEqual(merged["custom"], 42)


class TestSanitize(unittest.TestCase):
    def test_strips_7bit_and_8bit_escapes(self) -> None:
        payload = (
            "a\x1b[31mred\x1b[0m"
            "b\x1b]52;c;AAAA\x07"
            "c\x1bP1$q\x1b\\"
            "d\x1b_apc\x1b\\"
            "e\x1b^pm\x07"
            "f\x1bXsos\x1b\\"
            "g\x1bMc"
            "h\x9b31mC1\x9b0m"
            "i\x9d0;title\x9c"
        )
        self.assertEqual(sanitize.defuse(payload), "aredbcdefgchC1i")

    def test_strips_c0_del_c1_bidi_and_invisible(self) -> None:
        payload = (
            "hi\x00\x07\x08\x0b\x0c\x1f\x7f\x85"
            "\u061c\u200e\u200f\u202a\u202e\u2066\u2069"
            "\u00ad\u034f\u180e\u200b\u200c\u2060\u2064\ufeff\ufff9\ufffb"
            "\U000e0001\U000e007f!"
        )
        self.assertEqual(sanitize.defuse(payload), "hi!")

    def test_single_and_multiline(self) -> None:
        raw = b"line1\r\nline2\t\x1b[2Jend\n"
        self.assertEqual(sanitize.sanitize_single_line(raw), "line1 line2 end")
        self.assertEqual(sanitize.sanitize_multiline(raw), "line1\nline2    end\n")
        self.assertEqual(sanitize.draw_safe("a\nb"), "a b")
        self.assertEqual(sanitize.draw_safe("a\nb", multiline=True), "a\nb")


class TestWidth(unittest.TestCase):
    def test_cell_and_visible_width(self) -> None:
        self.assertEqual(width.cell_width("hello"), 5)
        self.assertEqual(width.cell_width("日本語"), 6)
        self.assertEqual(width.cell_width("e\u0301"), 1)
        styled = tokens.sgr("日本語", fg=39)
        self.assertEqual(width.visible_width(styled), 6)

    def test_clip_and_fit(self) -> None:
        self.assertEqual(width.clip("hello world", 8), "hello\u2026")
        self.assertEqual(width.fit("hi", 5), "hi   ")
        self.assertEqual(width.fit("hi", 5, align="right"), "   hi")
        self.assertEqual(width.fit("hi", 6, align="center"), "  hi  ")

    def test_clip_ansi_resets_style(self) -> None:
        styled = tokens.sgr("abcdefghij", fg=114, bold=True)
        clipped = width.clip_ansi(styled, 5)
        self.assertEqual(width.visible_width(clipped), 5)
        self.assertTrue(clipped.endswith("\x1b[0m"))
        self.assertTrue(clipped.startswith("\033[1;38;5;114m"))

    def test_wrap_prose(self) -> None:
        lines = width.wrap_prose("one two three four\nfive", 9)
        self.assertEqual(lines, ["one two", "three", "four", "five"])
        hard = width.wrap_prose("abcdefghij", 4)
        self.assertEqual(hard, ["abcd", "efgh", "ij"])


class TestChrome(unittest.TestCase):
    def test_lr_line_and_bars(self) -> None:
        line = chrome.lr_line("left", "right", 15)
        self.assertEqual(len(line), 15)
        self.assertTrue(line.startswith("left"))
        self.assertTrue(line.endswith("right"))

        tb = chrome.title_bar("Hermes", "2 active", width=30, color=False)
        self.assertEqual(width.visible_width(tb), 30)
        self.assertIn("HERMES", tb)
        self.assertIn("2 active", tb)

        tb_sub = chrome.title_bar("Hermes", "ok", width=40, subtitle="inbox", color=False, ascii_mode=False)
        self.assertIn("HERMES \u00b7 inbox", tb_sub)
        tb_sub_ascii = chrome.title_bar("Hermes", "ok", width=40, subtitle="inbox", color=False, ascii_mode=True)
        self.assertIn("HERMES | inbox", tb_sub_ascii)

        hb = chrome.hints_bar([("q", "Quit"), ("j/k", "Move")], 40, color=True)
        self.assertLessEqual(width.visible_width(hb), 40)
        hb_plain = chrome.hints_bar([("q", "Quit"), ("j/k", "Move")], width=40, right="1/10", color=False)
        self.assertTrue(hb_plain.startswith(" q Quit  j/k Move"))
        self.assertTrue(hb_plain.endswith("1/10"))
        self.assertNotIn("[q]", hb_plain)

        hb_click = chrome.hints_bar([("q", "Quit")], width=30, right="help", clickable=True, color=True)
        self.assertIn("\x1b[1;38;5;39m[q]\x1b[0m", hb_click)
        self.assertIn("help", hb_click)

        mb = chrome.minibuffer_bar("Filter:", "abc", width=20, color=False, ascii_mode=True)
        self.assertEqual(mb, "Filter: abc|")
        mb_uni = chrome.minibuffer_bar("Filter:", "abc", width=20, color=True, ascii_mode=False)
        self.assertIn("\x1b[38;5;39m\u258f\x1b[0m", mb_uni)
        self.assertEqual(chrome.minibuffer_bar("", "", width=20, color=True), "")
        self.assertEqual(chrome.minibuffer_bar("Filter:", "abc", width=20, active=False, color=False), "Filter: abc")

        sh = chrome.section_header("Workers", width=20, count=3, color=False, ascii_mode=True)
        self.assertEqual(sh, "  WORKERS")
        sh_rule = chrome.section_header("Workers", width=20, count=3, rule=True, color=False, ascii_mode=True)
        self.assertEqual(width.visible_width(sh_rule), 20)
        self.assertTrue(sh_rule.startswith("Workers (3) -"))

    def test_split_columns_and_compose_frame(self) -> None:
        cols = chrome.split_columns(["a", "b"], ["1", "2"], 20, left_width=8, gap=2)
        self.assertEqual(len(cols), 2)
        for ln in cols:
            self.assertLessEqual(width.visible_width(ln), 20)

        frame = chrome.compose_frame(
            "TOP",
            ["row1", "row2"],
            "BOT",
            width=12,
            height=6,
            notice="WARN",
        )
        lines = frame.split("\n")
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[0], "TOP")
        self.assertEqual(lines[1], "WARN")
        self.assertEqual(lines[2], "row1")
        self.assertEqual(lines[3], "row2")
        self.assertEqual(lines[4], "")
        self.assertEqual(lines[5], "BOT")


class TestComponents(unittest.TestCase):
    def test_viewport_state(self) -> None:
        vp = components.ViewportState(total=10, height=3)
        vp.move(4)
        self.assertEqual(vp.selected, 4)
        self.assertEqual(vp.visible_slice(), (2, 5))
        vp.page(-1)
        self.assertEqual(vp.selected, 2)
        vp.move(-10)
        self.assertEqual(vp.selected, 0)
        self.assertEqual(vp.offset, 0)

    def test_render_table_and_widgets(self) -> None:
        cols = [("Name", 10, "left"), ("State", 6, "left")]
        rows = [["alpha\x1b[31m!", "RUN"], ["beta", "EXIT"]]
        tbl = components.render_table(cols, rows, width=30, selected=0, color=True)
        self.assertEqual(len(tbl), 3)
        self.assertNotIn("\x1b[31m", tbl[1])
        self.assertIn("48;5;238", tbl[1])
        for ln in tbl:
            self.assertLessEqual(width.visible_width(ln), 30)

        self.assertEqual(components.render_tree_prefix([False, True], ascii_mode=True), "|  \\- ")
        self.assertEqual(components.render_tree_prefix([True, False], ascii_mode=False), "   \u251c\u2500 ")

        insp = components.render_inspector([("Goal", "hello world again")], width=24, title="Info", color=False)
        self.assertGreaterEqual(len(insp), 2)
        self.assertLessEqual(max(width.visible_width(x) for x in insp), 24)

        self.assertIn("[y/n]", components.render_confirm_bar("Delete?", width=30, color=False))
        self.assertEqual(
            components.render_confirm_bar("Delete? [y/N]", width=30, yes_label="y", no_label="n", color=False),
            "Delete? [y/N]",
        )
        self.assertEqual(
            components.render_confirm_bar("Delete? [y/n]", width=30, yes_label="y", no_label="N", color=False),
            "Delete? [y/n]",
        )
        help_lines = components.render_help_overlay([("q", "Quit")], width=30, color=False)
        self.assertEqual(len(help_lines), 2)
        self.assertEqual(help_lines[0], "KEYBINDINGS")
        self.assertTrue(help_lines[1].startswith("   q"))

        sel_line = components.apply_selected_bg(
            tokens.sgr("hi", fg=39) + " there",
            width=12,
            color=True,
        )
        self.assertTrue(sel_line.startswith("\x1b[48;5;238m"))
        self.assertIn("\x1b[0;48;5;238m", sel_line)
        self.assertTrue(sel_line.endswith("\x1b[0m"))
        self.assertEqual(width.visible_width(sel_line), 12)
        sel_plain = components.apply_selected_bg("hi there", width=12, color=False)
        self.assertEqual(sel_plain, "hi there    ")
        self.assertNotIn("\x1b", sel_plain)

        prose = components.render_prose_sheet(
            ["hello\x1b[31m world from untrusted prose", "second"],
            width=30,
            max_measure=20,
            color=False,
            ascii_mode=False,
        )
        self.assertTrue(all(ln.startswith(" \u2502 ") for ln in prose))
        self.assertTrue(all("\x1b" not in ln for ln in prose))
        prose_ascii = components.render_prose_sheet(["line"], width=30, color=False, ascii_mode=True)
        self.assertEqual(prose_ascii, [" | line"])
        self.assertEqual(len(components.render_empty_state("Nothing", width=20, hint="Press r", color=False)), 2)
        self.assertIn("x Boom", components.render_error_state("Boom", width=20, color=False, ascii_mode=True)[0])
        pbar = components.render_progress_bar(0.5, 20, color=False, ascii_mode=True)
        self.assertIn("50%", pbar)
        self.assertLessEqual(width.visible_width(pbar), 20)
        self.assertIn("Saved", components.render_notice("Saved", width=20, kind="success", color=False))


class TestInput(unittest.TestCase):
    def test_case_sensitive_and_navigation_keys(self) -> None:
        p = tui_input.InputParser(mouse=True)
        evs = p.feed(b"jJ\t\r\n\x7f\x03\x04\x15")
        self.assertEqual(
            [e.key for e in evs],
            ["j", "J", "tab", "enter", "backspace", "ctrl-c", "ctrl-d", "ctrl-u"],
        )
        self.assertTrue(evs[1].shift)
        self.assertFalse(evs[0].shift)

        nav = p.feed(b"\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F\x1b[5~\x1b[6~\x1b[Z")
        self.assertEqual(
            [e.key for e in nav],
            ["up", "down", "right", "left", "home", "end", "pgup", "pgdn", "shift-tab"],
        )

    def test_split_esc_and_unknown_sequences_drained(self) -> None:
        p = tui_input.InputParser(mouse=False, esc_timeout_s=0.05)
        self.assertEqual(p.feed(b"\x1b", now=1.0), [])
        self.assertEqual(p.flush(now=1.01), [])
        flushed = p.flush(now=1.10)
        self.assertEqual([e.key for e in flushed], ["esc"])

        # Unknown OSC, DCS, CSI, and disabled SGR mouse must not misfire keys
        evs = p.feed(
            b"\x1b]11;rgb:ffff/ffff/ffff\x07"
            b"\x1bP1$r\x1b\\"
            b"\x1b[1;5Q"
            b"\x1b[<0;10;5M"
            b"q",
            now=2.0,
        )
        self.assertEqual([e.key for e in evs], ["q"])

    def test_sgr_mouse_enabled(self) -> None:
        p = tui_input.InputParser(mouse=True)
        evs = p.feed(b"\x1b[<0;12;4M\x1b[<64;12;4M\x1b[<65;12;4M\x1b[<0;12;4m")
        self.assertEqual(
            [(e.kind, e.mouse_action, e.col, e.row) for e in evs],
            [
                ("mouse", "click", 12, 4),
                ("mouse", "wheel_up", 12, 4),
                ("mouse", "wheel_down", 12, 4),
                ("mouse", "release", 12, 4),
            ],
        )


class TestRuntime(unittest.TestCase):
    def test_importable_without_tmux_and_visibility(self) -> None:
        self.assertTrue(runtime.is_tmux_pane_visible(environ={}))
        self.assertTrue(
            runtime.is_tmux_pane_visible(
                environ={"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%1"},
                runner=lambda *args: (0, "1 1"),
            )
        )
        self.assertFalse(
            runtime.is_tmux_pane_visible(
                environ={"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%1"},
                runner=lambda *args: (0, "0 1"),
            )
        )
        self.assertFalse(
            runtime.is_tmux_pane_visible(
                environ={"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%1"},
                runner=lambda *args: (0, "1 0"),
            )
        )
        self.assertTrue(
            runtime.is_tmux_pane_visible(
                environ={"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%1"},
                runner=lambda *args: (1, "err"),
            )
        )
        # Verify lazy tmuxio.run call (not _run)
        with mock.patch("hermes_tmux.tmuxio.run", return_value=(0, "0 1")) as m_run:
            vis = runtime.is_tmux_pane_visible(
                environ={"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%9"}
            )
            self.assertFalse(vis)
            m_run.assert_called_once_with(
                "display-message", "-p", "-t", "%9", "#{window_active} #{session_attached}"
            )

    def test_adaptive_poller(self) -> None:
        poller = runtime.AdaptivePoller(now=100.0)
        self.assertEqual(poller.interval(visible=True, now=105.0), 2.0)
        self.assertEqual(poller.interval(visible=True, now=115.0), 5.0)
        self.assertEqual(poller.interval(visible=False, now=105.0), 10.0)
        poller.mark_pending(now=116.0)
        self.assertEqual(poller.interval(visible=True, now=116.1), 0.5)
        poller.clear_pending()
        self.assertEqual(poller.interval(visible=True, now=120.0), 2.0)

    def test_frame_differ(self) -> None:
        buf = io.StringIO()
        differ = runtime.FrameDiffer()
        self.assertTrue(differ.render("hello", 80, 24, stream=buf))
        first_len = len(buf.getvalue())
        self.assertFalse(differ.render("hello", 80, 24, stream=buf))
        self.assertEqual(len(buf.getvalue()), first_len)
        self.assertTrue(differ.render("hello", 81, 24, stream=buf))
        self.assertGreater(len(buf.getvalue()), first_len)
        differ.invalidate()
        self.assertTrue(differ.needs_render("hello", 81, 24))

    def test_terminal_session_sigwinch_and_restore(self) -> None:
        fake_in = io.StringIO("")
        fake_out = io.StringIO()
        with runtime.TerminalSession(
            mouse=True, hide_cursor=True, alt_screen=True, stdin=fake_in, stdout=fake_out
        ) as sess:
            if hasattr(signal, "SIGWINCH") and sess.wakeup_fd is not None:
                os.kill(os.getpid(), signal.SIGWINCH)
                _data, resized, _eof = sess.wait_input(0.2)
                self.assertTrue(resized)
        out = fake_out.getvalue()
        self.assertIn("\033[?1049h", out)
        self.assertIn("\033[?25l", out)
        self.assertIn("\033[?1006h", out)
        self.assertIn("\033[?1006l", out)
        self.assertIn("\033[?25h", out)
        self.assertIn("\033[?1049l", out)

    def test_terminal_session_notify_wakes_without_resized(self) -> None:
        fake_in = io.StringIO("")
        fake_out = io.StringIO()
        with runtime.TerminalSession(stdin=fake_in, stdout=fake_out) as sess:
            if sess.wakeup_fd is not None:
                timer = threading.Timer(0.02, sess.notify)
                timer.start()
                t0 = time.monotonic()
                data, resized, eof, woken = sess.wait_event(2.0)
                elapsed = time.monotonic() - t0
                timer.join(timeout=0.5)
                self.assertEqual(data, b"")
                self.assertFalse(resized)
                self.assertFalse(eof)
                self.assertTrue(woken)
                self.assertLess(elapsed, 0.5)
        # notify() after restore is a safe no-op
        sess.notify()

    def test_background_task_runner_basic_and_error(self) -> None:
        done = threading.Event()
        runner = tui.BackgroundTaskRunner(max_workers=2, on_complete=done.set)
        try:
            gen = runner.submit("refresh", lambda: {"count": 3})
            self.assertEqual(gen, 1)
            self.assertTrue(done.wait(1.0))
            results = runner.drain()
            self.assertEqual(len(results), 1)
            res = results[0]
            self.assertIsInstance(res, tui.TaskResult)
            self.assertEqual(res.slot, "refresh")
            self.assertEqual(res.kind, "read")
            self.assertTrue(res.ok)
            self.assertEqual(res.value, {"count": 3})
            self.assertEqual(res.error, "")
            self.assertEqual(res.generation, 1)
            self.assertGreaterEqual(res.elapsed_ms, 0.0)
            self.assertFalse(runner.in_flight())

            done.clear()

            def _boom() -> None:
                raise RuntimeError("backend down")

            gen2 = runner.submit("refresh", _boom)
            self.assertEqual(gen2, 2)
            self.assertTrue(done.wait(1.0))
            err_res = runner.drain()[0]
            self.assertFalse(err_res.ok)
            self.assertIsNone(err_res.value)
            self.assertIn("backend down", err_res.error)
        finally:
            runner.shutdown()

    def test_background_task_runner_dedupe_replace_and_cancel(self) -> None:
        gate1 = threading.Event()
        gate2 = threading.Event()
        started1 = threading.Event()
        done = threading.Event()
        runner = runtime.BackgroundTaskRunner(max_workers=2, on_complete=done.set)
        try:
            g1 = runner.submit(
                "detail",
                lambda: (started1.set(), gate1.wait(1.0), "old")[2],
            )
            self.assertEqual(g1, 1)
            self.assertTrue(started1.wait(1.0))
            self.assertTrue(runner.in_flight("detail"))
            # Dedupe rejects duplicate in-flight slot
            self.assertIsNone(runner.submit("detail", lambda: "dup"))

            # Replace bumps generation so old result is dropped on drain()
            g2 = runner.submit(
                "detail",
                lambda: (gate2.wait(1.0), "new")[1],
                replace=True,
            )
            self.assertEqual(g2, 2)
            gate1.set()
            gate2.set()
            # Wait until both finish
            deadline = time.monotonic() + 1.0
            while runner.in_flight("detail") and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.02)
            results = runner.drain()
            self.assertEqual([r.value for r in results], ["new"])
            self.assertEqual(results[0].generation, 2)

            # Cancel discards in-flight result
            gate3 = threading.Event()
            started3 = threading.Event()
            done.clear()
            g3 = runner.submit(
                "detail",
                lambda: (started3.set(), gate3.wait(1.0), "cancelled")[2],
            )
            self.assertEqual(g3, 3)
            self.assertTrue(started3.wait(1.0))
            runner.cancel_slot("detail")
            gate3.set()
            self.assertTrue(done.wait(1.0))
            self.assertEqual(runner.drain(), [])
        finally:
            gate1.set()
            gate2.set()
            runner.shutdown()

    def test_background_task_runner_bounds_and_single_mutation(self) -> None:
        gate = threading.Event()
        mut_gate = threading.Event()
        runner = runtime.BackgroundTaskRunner(max_workers=2)
        try:
            self.assertEqual(runner.submit("r1", lambda: gate.wait(1.0)), 1)
            self.assertEqual(runner.submit("r2", lambda: gate.wait(1.0)), 1)
            # 3rd read slot rejected because max_workers=2
            self.assertIsNone(runner.submit("r3", lambda: "nope"))

            # Mutation is allowed even with 2 reads in-flight when no mutation is active
            m1 = runner.submit("mut1", lambda: mut_gate.wait(1.0), kind="mutation")
            self.assertEqual(m1, 1)
            self.assertTrue(runner.mutation_in_flight())
            # 2nd concurrent mutation rejected
            self.assertIsNone(runner.submit("mut2", lambda: "nope", kind="mutation"))
        finally:
            gate.set()
            mut_gate.set()
            runner.shutdown()

    def test_background_task_runner_shutdown_does_not_block_on_hung_thread(self) -> None:
        hung_release = threading.Event()
        started = threading.Event()
        runner = runtime.BackgroundTaskRunner(max_workers=2)
        runner.submit("hung", lambda: (started.set(), hung_release.wait(5.0)))
        self.assertTrue(started.wait(1.0))

        t0 = time.monotonic()
        runner.shutdown(timeout_s=0.05)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.3)
        self.assertIsNone(runner.submit("after", lambda: 1))
        hung_release.set()


if __name__ == "__main__":
    unittest.main()
