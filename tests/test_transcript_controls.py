"""Tests for interactive worker transcript controls (Open, Finder, Copy)."""

from __future__ import annotations

import json
import os
import pty
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from hermes_tmux import cli, render, transcript, watch
from tests import test_tabs as T

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def tearDownModule() -> None:
    T.tearDownModule()


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _worker(
    deleg_id: str = "deleg_ctrl0001",
    task_index: int = 0,
    *,
    state: str = "completed",
    goal: str = "Verify transcript controls",
    session_id: str | None = "sess_ctrl_001",
    log_path: str | None = None,
    started: str = "2026-11-26 10:00:00",
    last_event: str = "2026-11-26 10:01:00",
):
    return types.SimpleNamespace(
        delegation_id=deleg_id,
        task_index=task_index,
        key=f"{deleg_id}#{task_index}",
        state=state,
        goal=goal,
        model="google/gemini-4-neon",
        session_id=session_id,
        log_path=log_path,
        started=started,
        last_event=last_event,
        duration_s=60.0 if state == "completed" else None,
        tool_count=2,
        last_call="read_file(x)",
        last_tool="read_file",
        last_error=None,
        last_message="Done.",
        summary="Done.",
        exit_reason="completed" if state == "completed" else None,
        review=None,
    )


class TestInputParser(unittest.TestCase):
    def test_single_keys_and_arrows(self):
        p = transcript.InputParser()
        evs = p.feed(b"ofcjkOFC\r\n\n\x1b[A\x1b[B\x1bOA\x1bOB")
        self.assertEqual(
            evs,
            [
                ("key", "o"),
                ("key", "f"),
                ("key", "c"),
                ("key", "j"),
                ("key", "k"),
                ("key", "o"),
                ("key", "f"),
                ("key", "c"),
                ("key", "enter"),
                ("key", "enter"),
                ("key", "up"),
                ("key", "down"),
                ("key", "up"),
                ("key", "down"),
            ],
        )

    def test_settled_at_ignores_future_timestamps(self):
        now_ts = datetime(2026, 11, 26, 12, 0, 0).timestamp()
        w_future = _worker(last_event="2026-11-27 12:00:00")
        w_minor = _worker(last_event="2026-11-26 12:00:03")
        self.assertIsNone(watch._settled_at(w_future, now=now_ts))
        self.assertEqual(watch._settled_at(w_minor, now=now_ts), now_ts)

    def test_sgr_mouse_click_and_wheel_and_release_ignored(self):
        p = transcript.InputParser()
        evs = p.feed(b"\x1b[<0;14;9M\x1b[<0;14;9m\x1b[<64;5;5M\x1b[<65;5;5M\x1b[<2;5;5M")
        self.assertEqual(
            evs,
            [
                ("click", 14, 9),
                ("wheel", "up"),
                ("wheel", "down"),
            ],
        )

    def test_unrelated_csi_and_alt_sequences_do_not_misfire_controls(self):
        p = transcript.InputParser()
        # Ctrl-Right (\x1b[1;5C), Shift-End (\x1b[1;2F), Alt-c (\x1bc), Alt-o (\x1bo)
        evs = p.feed(b"\x1b[1;5C\x1b[1;2F\x1bc\x1bo\x1bf")
        self.assertEqual(evs, [])

    def test_split_escape_sequence_reassembles(self):
        p = transcript.InputParser()
        self.assertEqual(p.feed(b"\x1b[<0;"), [])
        self.assertEqual(p.feed(b"22;12M"), [("click", 22, 12)])

    def test_stale_bare_esc_does_not_swallow_later_key(self):
        p = transcript.InputParser()
        self.assertEqual(p.feed(b"\x1b"), [])
        p._esc_at -= 1.0  # simulate >50ms elapsed
        self.assertEqual(p.feed(b"c"), [("key", "c")])

    def test_osc_dcs_apc_string_sequences_do_not_misfire_keys(self):
        p = transcript.InputParser()
        # OSC 11 color response (contains 'f' and 'c'), DCS with ST, APC with ST, then real 'o'
        payload = (
            b"\x1b]11;rgb:ffff/cccc/0000\x07"
            b"\x1bP+r6f6663\x1b\\"
            b"\x1b_Gofc=1\x1b\\"
            b"o"
        )
        self.assertEqual(p.feed(payload), [("key", "o")])

    def test_split_osc_st_terminator_reassembles_cleanly(self):
        p = transcript.InputParser()
        self.assertEqual(p.feed(b"\x1b]11;rgb:ffff/cccc\x1b"), [])
        self.assertEqual(p.feed(b"\\f"), [("key", "f")])


class TestRenderInteractiveControls(unittest.TestCase):
    NOW = datetime(2026, 11, 26, 10, 2, 0)

    def test_default_render_unchanged_without_controls(self):
        workers = [_worker("deleg_r001", 0, state="running"), _worker("deleg_r002", 0, state="completed")]
        out = render.render(workers, width=100, now=self.NOW)
        self.assertNotIn("[o] Open", out)
        self.assertNotIn("\u25b8", out)

    def test_controls_hitboxes_match_rendered_columns_across_widths(self):
        workers = [
            _worker("deleg_w001", 0, state="running", goal="Active worker"),
            _worker("deleg_w002", 0, state="completed", goal="Completed worker"),
        ]
        for width in (48, 100, 180):
            hm: dict = {}
            out = render.render(
                workers,
                width=width,
                height=24,
                now=self.NOW,
                colour=True,
                selected_key="deleg_w002#0",
                controls=True,
                status_message="Copied transcript (1.2 KB)",
                hit_map=hm,
            )
            plain_lines = [_strip_ansi(line) for line in out.splitlines()]
            self.assertLessEqual(len(plain_lines), 24)
            self.assertEqual(hm["worker_order"], ["deleg_w001#0", "deleg_w002#0"])
            # Selected marker appears on deleg_w002#0
            self.assertTrue(any("\u25b8" in line and "Completed worker" in line for line in plain_lines))
            # Exact hitbox verification for each button
            if width >= 68:
                expected_labels = {"tab": "[Enter] Tab", "open": "[o] Open (.md)", "finder": "[f] Finder", "copy": "[c] Copy"}
            elif width >= 52:
                expected_labels = {"tab": "[Enter] Tab", "open": "[o] .md", "finder": "[f] Finder", "copy": "[c] Copy"}
            else:
                expected_labels = {"tab": "[Enter] Tab", "open": "[o] .md", "finder": "[f] Find", "copy": "[c] Copy"}
            for act, label in expected_labels.items():
                self.assertIn(act, hm["controls"], f"missing {act} at width={width}")
                row, c1, c2 = hm["controls"][act]
                line = plain_lines[row - 1]
                self.assertEqual(line[c1 - 1 : c2], label, f"width={width} act={act} line={line!r}")
            # Row-to-worker mapping hits actual worker titles
            for wkey, goal in (("deleg_w001#0", "Active worker"), ("deleg_w002#0", "Completed worker")):
                rows = [r for r, k in hm["row_to_worker"].items() if k == wkey]
                self.assertTrue(rows)
                self.assertTrue(any(goal in plain_lines[r - 1] for r in rows))

    def test_short_height_and_cjk_and_empty_preserve_controls_footer(self):
        workers = [
            _worker("deleg_cjk01", 0, state="running", goal="日本語タスクの検証と確認"),
            _worker("deleg_cjk02", 0, state="completed", goal="完了タスク"),
        ]
        hm: dict = {}
        out = render.render(
            workers, width=60, height=8, now=self.NOW,
            selected_key="deleg_cjk01#0", controls=True, hit_map=hm,
        )
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 8)
        self.assertEqual(set(hm["controls"].keys()), {"tab", "open", "finder", "copy"})

        hm_empty: dict = {}
        out_empty = render.render(
            [], width=60, height=6, now=self.NOW,
            controls=True, status_message="No worker selected", status_error=True, hit_map=hm_empty,
        )
        empty_lines = out_empty.splitlines()
        self.assertLessEqual(len(empty_lines), 6)
        self.assertEqual(set(hm_empty["controls"].keys()), {"tab", "open", "finder", "copy"})
        self.assertFalse(hm_empty["has_live"])
        self.assertIn("No worker selected", out_empty)


class TestTranscriptActions(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hx_tx_ctrl_")
        self.home = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _ok_proc(self, stdout: str = "", stderr: str = ""):
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)

    def _fail_proc(self, rc: int = 1, stderr: str = "failed"):
        return subprocess.CompletedProcess(args=[], returncode=rc, stdout="", stderr=stderr)

    def test_copy_sends_markdown_to_pbcopy_with_zero_file_creation(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return self._ok_proc()

        w = _worker("deleg_copy01", 0, state="completed", session_id="sess_copy_1")
        md_body = "# Transcript\n\nFull untruncated body\n"
        with mock.patch("hermes_tmux.transcript.export_session_markdown", return_value=(md_body, None)):
            ok, msg, exported = transcript.run_transcript_action(
                "copy", worker=w, home=self.home, runner=fake_run
            )

        self.assertTrue(ok, msg)
        self.assertIsNone(exported)
        self.assertIn("Copied transcript", msg)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["pbcopy"])
        self.assertEqual(calls[0][1]["input"], md_body)
        self.assertFalse(transcript.exports_dir(self.home).exists())

    def test_open_exports_and_uses_coteditor_then_fallback(self):
        w = _worker("deleg_open01", 0, state="running", session_id="sess_open_1")
        md_body = "> Note: active\n\n# Active Transcript\n"

        # 1. CotEditor succeeds
        calls = []

        def fake_cot(argv, **kwargs):
            calls.append(argv)
            return self._ok_proc()

        with mock.patch("hermes_tmux.transcript.export_session_markdown", return_value=(md_body, None)):
            ok, msg, exported = transcript.run_transcript_action(
                "open", worker=w, home=self.home, runner=fake_cot
            )
        self.assertTrue(ok, msg)
        self.assertIsNotNone(exported)
        assert exported is not None
        self.assertTrue(exported.is_file())
        self.assertEqual(exported.read_text(encoding="utf-8"), md_body)
        self.assertIn("CotEditor", msg)
        self.assertEqual(calls, [["open", "-a", "CotEditor", str(exported)]])

        # 2. CotEditor unavailable -> fallback to default editor (`open <path>`)
        calls2 = []

        def fake_fallback(argv, **kwargs):
            calls2.append(argv)
            if argv[:3] == ["open", "-a", "CotEditor"]:
                return self._fail_proc(1, "Unable to find application named 'CotEditor'")
            return self._ok_proc()

        with mock.patch("hermes_tmux.transcript.export_session_markdown", return_value=(md_body, None)):
            ok2, msg2, exported2 = transcript.run_transcript_action(
                "open", worker=w, home=self.home, runner=fake_fallback
            )
        self.assertTrue(ok2, msg2)
        self.assertIn("default editor", msg2)
        self.assertEqual(
            calls2,
            [
                ["open", "-a", "CotEditor", str(exported2)],
                ["open", str(exported2)],
            ],
        )

    def test_finder_exports_and_reveals_with_open_R(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return self._ok_proc()

        w = _worker("deleg_find01", 0, state="completed", session_id="sess_find_1")
        md_body = "# Finder Transcript\n"
        with mock.patch("hermes_tmux.transcript.export_session_markdown", return_value=(md_body, None)):
            ok, msg, exported = transcript.run_transcript_action(
                "finder", worker=w, home=self.home, runner=fake_run
            )
        self.assertTrue(ok, msg)
        self.assertIsNotNone(exported)
        assert exported is not None
        self.assertTrue(exported.is_file())
        self.assertIn("Revealed in Finder", msg)
        self.assertEqual(calls, [["open", "-R", str(exported)]])

    def test_unavailable_transcript_creates_no_files_and_does_not_invoke_tools(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return self._ok_proc()

        w_no_sid = _worker("deleg_nosid", 0, state="running", session_id=None)
        for act in ("open", "finder", "copy"):
            ok, msg, exported = transcript.run_transcript_action(
                act, worker=w_no_sid, home=self.home, runner=fake_run
            )
            self.assertFalse(ok)
            self.assertIsNone(exported)
            self.assertIn("Transcript unavailable", msg)
        self.assertEqual(calls, [])
        self.assertFalse(transcript.exports_dir(self.home).exists())

    def test_cli_transcript_action_flags_parse_and_dispatch(self):
        parser = cli.build_parser()
        for flag, expected in (("--open", "open"), ("--finder", "finder"), ("--copy", "copy")):
            args = parser.parse_args(["transcript", "abc12345#0", flag])
            with mock.patch("hermes_tmux.transcript.run_transcript_action", return_value=(True, "ok", None)) as m:
                rc = cli.cmd_transcript(args)
            self.assertEqual(rc, 0)
            m.assert_called_once_with(expected, ref="abc12345#0")

    def test_open_t_fallback_and_all_editors_failing(self):
        w = _worker("deleg_fb01", 0, state="completed", session_id="sess_fb_1")
        md_body = "# Fallback test\n"

        # CotEditor and plain `open` fail -> `open -t` succeeds
        calls = []

        def fake_open_t(argv, **kwargs):
            calls.append(argv)
            if argv[:2] == ["open", "-t"]:
                return self._ok_proc()
            return self._fail_proc(1, "no app")

        with mock.patch("hermes_tmux.transcript.export_session_markdown", return_value=(md_body, None)):
            ok, msg, exported = transcript.run_transcript_action(
                "open", worker=w, home=self.home, runner=fake_open_t
            )
        self.assertTrue(ok, msg)
        self.assertIn("default editor", msg)
        self.assertEqual(
            calls,
            [
                ["open", "-a", "CotEditor", str(exported)],
                ["open", str(exported)],
                ["open", "-t", str(exported)],
            ],
        )

        # All editors fail -> returns (False, "Open failed: ...", exported)
        with mock.patch("hermes_tmux.transcript.export_session_markdown", return_value=(md_body, None)):
            ok2, msg2, _exp2 = transcript.run_transcript_action(
                "open", worker=w, home=self.home, runner=lambda argv, **kw: self._fail_proc(1, "boom")
            )
        self.assertFalse(ok2)
        self.assertIn("Open failed", msg2)

    def test_export_filename_sanitizes_traversal_tokens(self):
        name = transcript._export_filename(
            {"delegation_id": "../../etc/passwd", "task_index": "../0", "session_id": "../../evil"}
        )
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)
        self.assertTrue(name.startswith("worker-") and name.endswith(".md"))

    def test_run_tail_restores_tty_and_cursor_on_early_emit_failure(self):
        restored = []
        with mock.patch("hermes_tmux.transcript.colour_enabled", return_value=True), \
             mock.patch("hermes_tmux.transcript.interactive_tty", return_value=lambda: restored.append(True)), \
             mock.patch("hermes_tmux.transcript.quiet_tty", return_value=lambda: restored.append(True)), \
             mock.patch("hermes_tmux.transcript._emit", return_value=False), \
             mock.patch("sys.stdout") as fake_out:
            rc = transcript.run_tail(str(self.home / "nonexistent.log"), follow=True)
        self.assertEqual(rc, 0)
        self.assertEqual(restored, [True])
        writes = "".join(call.args[0] for call in fake_out.write.call_args_list if call.args)
        self.assertIn("\033[?25h", writes)


def _seed_session_via_hermes_runtime(home: Path, session_id: str, content: str, completed: bool = True) -> bool:
    """Seed an isolated SessionDB using the authoritative Hermes runtime (works under any test Python)."""
    agent_root = transcript._find_hermes_agent_root()
    runtime = transcript._resolve_hermes_runtime(agent_root)
    if agent_root is None or runtime is None:
        return False
    mode, py_exe = runtime
    env = dict(os.environ)
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    env.pop("HERMES_HOME", None)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    code = (
        "import os, sys; from pathlib import Path; "
        "agent_root, target_home, sid, content, comp = sys.argv[1:6]; "
        "sys.path.insert(0, agent_root); "
        "sys._hermes_pin_default_home = True; "
        "import hermes_bootstrap; "
        "from persistence.sqlite import SQLiteBackend; "
        "from persistence_assembly import profile_scope; "
        "from persistence.conversation.sessions import NewSession; "
        "from persistence.conversation.messages import NewMessage; "
        "h = Path(target_home); "
        "scope = profile_scope(home=h); "
        "backend = SQLiteBackend({scope.hermes_home_key: h / 'state.db'}); "
        "store = backend.open(scope); "
        "store.sessions.create(NewSession(session_id=sid, source='subagent', model='google/gemini-4-neon')); "
        "store.messages.append(sid, NewMessage(role='assistant', content=content)); "
        "comp == '1' and store.sessions.end(sid, 'completed'); "
        "backend.close()"
    )
    argv = [py_exe, "-I", "-c", code, str(agent_root), str(home), session_id, content, "1" if completed else "0"]
    if mode != "store_bootstrap":
        env["PYTHONPATH"] = str(agent_root)
        argv = [py_exe, "-c", code.replace("import hermes_bootstrap; ", ""), str(agent_root), str(home), session_id, content, "1" if completed else "0"]
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
    return proc.returncode == 0


def _install_macos_shims(bin_dir: Path, log_file: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    open_shim = bin_dir / "open"
    open_shim.write_text(
        "#!/bin/sh\n"
        f"printf 'OPEN:%s\\n' \"$*\" >> {json.dumps(str(log_file))}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    open_shim.chmod(open_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    pbcopy_shim = bin_dir / "pbcopy"
    pbcopy_shim.write_text(
        "#!/bin/sh\n"
        f"cat > {json.dumps(str(bin_dir / 'clipboard.txt'))}\n"
        f"printf 'PBCOPY:ok\\n' >> {json.dumps(str(log_file))}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    pbcopy_shim.chmod(pbcopy_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipIf(T.SKIP, "tmux not installed")
class TestTmuxInteractiveTranscriptControls(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        T._tmux("start-server")

    def test_agents_overview_keyboard_and_mouse_controls_and_worker_tab_keys(self):
        with T.Sandbox() as box, tempfile.TemporaryDirectory(prefix="hx_shims_") as shim_td:
            shim_dir = Path(shim_td)
            shim_log = shim_dir / "actions.log"
            _install_macos_shims(shim_dir, shim_log)

            # Seed one active and one completed SessionDB record
            sid_active = "sess_e2e_active_1"
            sid_done = "sess_e2e_done_1"
            seeded_a = _seed_session_via_hermes_runtime(
                box.home, sid_active, "ACTIVE_FULL_MARKDOWN_SENTINEL", completed=False
            )
            seeded_d = _seed_session_via_hermes_runtime(
                box.home, sid_done, "COMPLETED_FULL_MARKDOWN_SENTINEL", completed=True
            )
            if not (seeded_a and seeded_d):
                self.skipTest("Hermes SessionDB runtime unavailable in this environment")

            # Add active worker + completed worker to isolated HERMES_HOME
            box.add_delegation(
                "deleg_e2eact01",
                [{"goal": "Active e2e worker", "status": "running"}],
            )
            box.add_delegation(
                "deleg_e2edon01",
                [{"goal": "Completed e2e worker", "status": "completed"}],
            )
            # Stamp authoritative session_id into manifests and live log headers
            for deleg_id, sid in (("deleg_e2eact01", sid_active), ("deleg_e2edon01", sid_done)):
                mp = box.live() / deleg_id / "manifest.json"
                mdata = json.loads(mp.read_text(encoding="utf-8"))
                mdata["tasks"][0]["session_id"] = sid
                mp.write_text(json.dumps(mdata), encoding="utf-8")
                lp = box.live() / deleg_id / "task-0.log"
                lp.write_text(f"session: {sid}\n" + lp.read_text(encoding="utf-8"), encoding="utf-8")
            # Ensure PATH in caller shell + tmux session includes shim_dir FIRST so open/pbcopy are intercepted
            T._tmux("send-keys", "-t", box.pane_id, f"export PATH={shim_dir}:$PATH", "Enter")
            time.sleep(0.15)

            rc = box.cli("up")
            self.assertEqual(rc, 0)
            self.assertTrue(
                T.wait_for(lambda: len(box.tabs()) >= 1, timeout=15),
                f"expected active worker tab, got {box.tabs()!r}",
            )

            # Locate agents pane
            agents_win = box.window("agents")
            self.assertIsNotNone(agents_win)
            agents_pane = T._tmux("list-panes", "-t", agents_win["id"], "-F", "#{pane_id}")[1].strip().splitlines()[0]

            # Wait for controls bar to render in agents pane
            self.assertTrue(
                T.wait_for(
                    lambda: "[o] Open" in T._tmux("capture-pane", "-p", "-t", agents_pane)[1],
                    timeout=10,
                ),
                T._tmux("capture-pane", "-p", "-t", agents_pane)[1],
            )

            # 1. Press 'c' in agents pane -> copies active worker markdown, ZERO export files
            T._tmux("send-keys", "-t", agents_pane, "c")
            self.assertTrue(
                T.wait_for(lambda: (shim_dir / "clipboard.txt").is_file(), timeout=15),
                T._tmux("capture-pane", "-p", "-t", agents_pane)[1],
            )
            clip = (shim_dir / "clipboard.txt").read_text(encoding="utf-8")
            self.assertIn("ACTIVE_FULL_MARKDOWN_SENTINEL", clip)
            self.assertIn("still running", clip)
            self.assertFalse(transcript.exports_dir(box.home).exists())

            # 2. Press 'j' to select completed worker, then click [o] Open via SGR mouse sequence
            T._tmux("send-keys", "-t", agents_pane, "j")
            self.assertTrue(
                T.wait_for(
                    lambda: any(
                        "\u25b8" in line and "Completed e2e worker" in line
                        for line in T._tmux("capture-pane", "-p", "-t", agents_pane)[1].splitlines()
                    ),
                    timeout=5,
                ),
                T._tmux("capture-pane", "-p", "-t", agents_pane)[1],
            )
            captured_lines = T._tmux("capture-pane", "-p", "-t", agents_pane)[1].splitlines()
            bar_row = next(i + 1 for i, l in enumerate(captured_lines) if "[o] Open" in l)
            open_col = captured_lines[bar_row - 1].index("[o] Open") + 2  # 1-based inside button
            finder_col = captured_lines[bar_row - 1].index("[f] Finder") + 2

            # Send SGR left-click directly to agents pane PTY via send-keys -l
            T._tmux("send-keys", "-t", agents_pane, "-l", f"\x1b[<0;{open_col};{bar_row}M\x1b[<0;{open_col};{bar_row}m")
            self.assertTrue(
                T.wait_for(
                    lambda: shim_log.is_file() and "OPEN:-a CotEditor " in shim_log.read_text(encoding="utf-8"),
                    timeout=15,
                ),
                T._tmux("capture-pane", "-p", "-t", agents_pane)[1],
            )
            log_text = shim_log.read_text(encoding="utf-8")
            self.assertIn("OPEN:-a CotEditor ", log_text)
            exported_files = list(transcript.exports_dir(box.home).glob("*.md"))
            self.assertTrue(exported_files)
            self.assertIn("COMPLETED_FULL_MARKDOWN_SENTINEL", exported_files[0].read_text(encoding="utf-8"))

            # 3. Click [f] Finder -> invokes open -R
            T._tmux("send-keys", "-t", agents_pane, "-l", f"\x1b[<0;{finder_col};{bar_row}M\x1b[<0;{finder_col};{bar_row}m")
            self.assertTrue(
                T.wait_for(
                    lambda: "OPEN:-R " in shim_log.read_text(encoding="utf-8"),
                    timeout=15,
                ),
                shim_log.read_text(encoding="utf-8"),
            )

            # 3b. Click on the Active e2e worker row -> moves selection back to Active e2e worker
            cap_now = T._tmux("capture-pane", "-p", "-t", agents_pane)[1].splitlines()
            active_row = next(i + 1 for i, l in enumerate(cap_now) if "Active e2e worker" in l)
            active_col = cap_now[active_row - 1].index("Active e2e worker") + 2
            T._tmux("send-keys", "-t", agents_pane, "-l", f"\x1b[<0;{active_col};{active_row}M\x1b[<0;{active_col};{active_row}m")
            self.assertTrue(
                T.wait_for(
                    lambda: any(
                        "\u25b8" in line and "Active e2e worker" in line
                        for line in T._tmux("capture-pane", "-p", "-t", agents_pane)[1].splitlines()
                    ),
                    timeout=5,
                ),
                T._tmux("capture-pane", "-p", "-t", agents_pane)[1],
            )

            # 4. Worker tab keyboard control ('c') + header visibility + copy-mode scrolling preserved
            wtab = box.tabs()["deleg_e2eact01#0"]
            wpane = wtab["pane"]
            self.assertTrue(
                T.wait_for(
                    lambda: "controls: [o] Open  [f] Finder  [c] Copy"
                    in T._tmux("capture-pane", "-p", "-t", wpane)[1],
                    timeout=10,
                ),
                T._tmux("capture-pane", "-p", "-t", wpane)[1],
            )
            (shim_dir / "clipboard.txt").unlink(missing_ok=True)
            T._tmux("send-keys", "-t", wpane, "c")
            self.assertTrue(
                T.wait_for(lambda: (shim_dir / "clipboard.txt").is_file(), timeout=15),
                "worker tab 'c' did not trigger pbcopy",
            )
            self.assertIn("ACTIVE_FULL_MARKDOWN_SENTINEL", (shim_dir / "clipboard.txt").read_text(encoding="utf-8"))
            # Enter copy-mode in worker pane to verify native tmux scrolling still works
            T._tmux("copy-mode", "-t", wpane)
            self.assertEqual(T._format(wpane, "#{pane_in_mode}"), "1")
            T._tmux("send-keys", "-t", wpane, "-X", "cancel")
            self.assertEqual(T._format(wpane, "#{pane_in_mode}"), "0")


if __name__ == "__main__":
    unittest.main()
