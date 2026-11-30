"""Cross-consumer and cross-language TUI token parity & reuse tests."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hermes_tmux import cli, labels, registry, render
from hermes_tmux.tui import chrome, components, sanitize, tokens, width as tui_width

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONTRACT_PATH = _REPO_ROOT / "contracts" / "tui-tokens.v1.json"
_HXMAIL_RENDER_RS = Path("/Users/sein/Code/hermes-terminal-env/crates/hxmail/src/render.rs")


class TestTokenContractParity(unittest.TestCase):
    def setUp(self) -> None:
        self.contract = json.loads(_CONTRACT_PATH.read_text(encoding="utf-8"))

    def test_palette_matches_contract(self) -> None:
        pal = tokens.PALETTE
        expected = self.contract["palette"]
        self.assertEqual(pal.primary, expected["primary"])
        self.assertEqual(pal.dim, expected["dim"])
        self.assertEqual(pal.grey, expected["grey"])
        self.assertEqual(pal.blue, expected["blue"])
        self.assertEqual(pal.green, expected["green"])
        self.assertEqual(pal.amber, expected["amber"])
        self.assertEqual(pal.red, expected["red"])
        self.assertEqual(pal.selected_bg, expected["selected_bg"])

    def test_states_match_contract(self) -> None:
        pal_map = self.contract["palette"]
        contract_states = self.contract["states"]
        self.assertEqual(set(tokens.STATES.keys()), set(contract_states.keys()))
        for name, spec in contract_states.items():
            tok = tokens.STATES[name]
            self.assertEqual(tok.unicode_glyph, spec["unicode"], name)
            self.assertEqual(tok.ascii_glyph, spec["ascii"], name)
            self.assertEqual(tok.color_name, spec["color"], name)
            self.assertEqual(tok.color_index, pal_map[spec["color"]], name)
            self.assertEqual(tok.label, spec["label"], name)

    def test_labels_states_source_from_palette_and_match_contract(self) -> None:
        pal_map = self.contract["palette"]
        expected_map = {
            "run": "green",
            "stall": "amber",
            "done": "dim",
            "fail": "red",
            "other": "dim",
        }
        for kind, color_name in expected_map.items():
            self.assertEqual(labels._STATES[kind][2], pal_map[color_name], kind)
            self.assertEqual(labels.colour(kind), tokens.PALETTE.color(color_name), kind)

    def test_render_py_uses_palette_and_matches_contract_colors(self) -> None:
        self.assertIs(render.PALETTE, tokens.PALETTE)
        now = datetime(2026, 11, 29, 12, 0, 0)
        workers = [
            SimpleNamespace(
                delegation_id="deleg_run1",
                task_index=0,
                key="deleg_run1#0",
                role="executor",
                model="glm-5",
                goal="Running worker task",
                state="running",
                phase="tool",
                last_call="read(a.py)",
                started=datetime(2026, 11, 29, 11, 59, 0),
                last_event=datetime(2026, 11, 29, 11, 59, 55),
            ),
            SimpleNamespace(
                delegation_id="deleg_stall1",
                task_index=0,
                key="deleg_stall1#0",
                role="executor",
                model="glm-5",
                goal="Stalled worker task",
                state="running",
                phase="think",
                started=datetime(2026, 11, 29, 11, 30, 0),
                last_event=datetime(2026, 11, 29, 11, 40, 0),
            ),
            SimpleNamespace(
                delegation_id="deleg_fail1",
                task_index=0,
                key="deleg_fail1#0",
                role="executor",
                model="glm-5",
                goal="Failed worker task",
                state="failed",
                exit_reason="error",
                last_error="boom",
                started=datetime(2026, 11, 29, 11, 55, 0),
                last_event=datetime(2026, 11, 29, 11, 56, 0),
            ),
        ]
        out = render.render(
            workers,
            width=110,
            now=now,
            colour=True,
            tabs={"deleg_run1#0": "2"},
            selected_key="deleg_run1#0",
        )
        pal = self.contract["palette"]
        for key in ("blue", "green", "amber", "red", "dim"):
            self.assertIn(f"\033[38;5;{pal[key]}m", out.replace(";38;5;", "\033[38;5;"))

    def test_hxmail_rust_palette_parity_when_present(self) -> None:
        if not _HXMAIL_RENDER_RS.is_file():
            self.skipTest(f"{_HXMAIL_RENDER_RS} not present on disk")
        src = _HXMAIL_RENDER_RS.read_text(encoding="utf-8")
        # Parse `fn <name>(...) -> Style { ... Color::Indexed(N) ... }` from impl Palette
        m_block = re.search(r"impl\s+Palette\s*\{(.*?)\n\}", src, re.DOTALL)
        if m_block is None:
            self.fail("impl Palette block not found in hxmail render.rs")
        block = m_block.group(1)
        fn_colors = {}
        for fn_name, fn_body in re.findall(
            r"fn\s+(\w+)\s*\([^)]*\)\s*->\s*Style\s*\{(.*?)\n    \}",
            block,
            re.DOTALL,
        ):
            idx_m = re.search(r"Color::Indexed\((\d+)\)", fn_body)
            if idx_m:
                fn_colors[fn_name] = idx_m.group(1)
        pal = self.contract["palette"]
        for name in ("dim", "grey", "blue", "green", "amber", "red", "selected_bg"):
            self.assertIn(name, fn_colors, f"missing Palette::{name} in hxmail render.rs")
            self.assertEqual(int(fn_colors[name]), pal[name], f"hxmail Palette::{name} mismatch")


class TestSanitizeDelegation(unittest.TestCase):
    def test_labels_defuse_and_render_clean_strip_escapes_and_bidi(self) -> None:
        hostile = (
            "ok"
            "\x1b[31mCSI\x1b[0m"
            "\x1b]52;c;AAAA\x07"
            "\x1b]8;;https://evil.invalid\x1b\\LINK\x1b]8;;\x1b\\"
            "\x1bP1$q\x1b\\"
            "\x9b31mC1CSI\x9b0m"
            "\x9d0;C1OSC\x9c"
            "\u202eBIDI\u2066"
            "\x00\x07\x7f\x85"
            "end"
        )
        defused = labels.defuse(hostile)
        cleaned = render._clean(hostile)
        self.assertEqual(defused, sanitize.defuse(hostile, replacement=" "))
        for out in (defused, cleaned):
            self.assertNotIn("\x1b", out)
            self.assertNotIn("\x9b", out)
            self.assertNotIn("\x9d", out)
            self.assertNotIn("\x9c", out)
            self.assertNotIn("\u202e", out)
            self.assertNotIn("\u2066", out)
            self.assertNotIn("[31m", out)
            self.assertIn("ok", out)
            self.assertIn("end", out)


class TestLabelsWidthDelegation(unittest.TestCase):
    def test_width_helpers_delegate_and_preserve_clip_contract(self) -> None:
        self.assertEqual(labels.cell_width("hello"), tui_width.cell_width("hello"))
        self.assertEqual(labels.cell_width("中文"), tui_width.cell_width("中文"))
        self.assertEqual(labels.take_cells("中文abc", 4), tui_width.take_cells("中文abc", 4))
        self.assertEqual(labels.clip("abcdef", 1), "a")
        self.assertEqual(labels.clip("abcdef", 2), "a\u2026")


class TestRegistryReaAvailability(unittest.TestCase):
    def test_resolve_executable_rea_falls_back_to_hermes_tools_rea_mjs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rea_mjs = Path(td) / "tools" / "rea" / "scripts" / "rea.mjs"
            rea_mjs.parent.mkdir(parents=True)
            rea_mjs.write_text("#!/usr/bin/env node\n", encoding="utf-8")
            with mock.patch("shutil.which", return_value=None), \
                 mock.patch.dict(os.environ, {"HERMES_HOME": td}), \
                 mock.patch("pathlib.Path.home", return_value=Path(td)):
                self.assertEqual(registry.resolve_executable("rea"), str(rea_mjs))

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("shutil.which", return_value=None), \
                 mock.patch.dict(os.environ, {"HERMES_HOME": td}), \
                 mock.patch("pathlib.Path.home", return_value=Path(td)):
                self.assertIsNone(registry.resolve_executable("rea"))


class TestAppsTableRendering(unittest.TestCase):
    def _run_apps(self, *, cols: int, env_extra: dict[str, str]) -> str:
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"HERMES_HOME": td, "COLUMNS": str(cols), **env_extra}), \
             redirect_stdout(out):
            rc = cli.main(["apps"])
        self.assertEqual(rc, 0)
        return out.getvalue()

    def test_apps_ascii_and_no_color(self) -> None:
        text = self._run_apps(
            cols=100,
            env_extra={"HERMES_TMUX_ASCII": "1", "NO_COLOR": "1"},
        )
        self.assertNotIn("\x1b", text)
        self.assertTrue(all(ord(ch) < 128 for ch in text))
        self.assertIn("HERMES ECOSYSTEM APPS", text)
        self.assertIn("hx:processes", text)

    def test_apps_wide_and_narrow_widths(self) -> None:
        for cols in (44, 80, 140):
            text = self._run_apps(cols=cols, env_extra={"NO_COLOR": "1"})
            lines = text.splitlines()
            self.assertGreaterEqual(len(lines), 3)
            for ln in lines:
                self.assertLessEqual(
                    tui_width.visible_width(ln),
                    cols,
                    f"line exceeded width {cols}: {ln!r}",
                )


class TestHxmailHxAgentsChromeParity(unittest.TestCase):
    def test_top_level_exports_and_hxmail_grammar(self) -> None:
        from hermes_tmux import tui

        self.assertIs(tui.apply_selected_bg, components.apply_selected_bg)
        self.assertIs(tui.render_prose_sheet, components.render_prose_sheet)

        # Clean section header (no rule, no count)
        self.assertEqual(
            chrome.section_header("Agents", width=30, count=5, color=False),
            "  AGENTS",
        )
        # Bracketless hints_bar with right-aligned counter
        hints = chrome.hints_bar([("j/k", "select"), ("q", "quit")], width=40, right="1/5", color=False)
        self.assertTrue(hints.startswith(" j/k select  q quit"))
        self.assertTrue(hints.endswith("1/5"))
        # Selected bg survives inner resets
        row = components.apply_selected_bg("\x1b[38;5;114mRUN\x1b[0m worker", width=20, color=True)
        self.assertIn("\x1b[0;48;5;238m", row)
        self.assertEqual(tui_width.visible_width(row), 20)


if __name__ == "__main__":
    unittest.main()
