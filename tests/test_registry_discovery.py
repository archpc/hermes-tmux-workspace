"""Unit tests for canonical app registry, drop-in discovery, `apps`, and `launch`."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from hermes_tmux import cli, registry


class TestRegistryCore(unittest.TestCase):
    def test_aux_roles_exact_order_and_cli_binding(self):
        expected = ("logs", "tests", "debug", "rea", "mail", "testbench", "processes")
        self.assertEqual(registry.aux_roles(), expected)
        self.assertEqual(cli.AUX_ROLES, expected)

    def test_builtin_fallback_when_contract_missing(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "contracts" / "apps-registry.v1.json"
            with mock.patch.object(registry, "contract_path", return_value=missing), \
                 mock.patch.dict(os.environ, {"HERMES_HOME": td}):
                reg = registry.load_registry()
        self.assertEqual(reg["schema_version"], "1.0.0")
        self.assertEqual(reg["namespace"], "hx")
        ids = [a["id"] for a in reg["applications"]]
        self.assertEqual(
            ids,
            ["hermes", "agents", "mail", "processes", "testbench", "logs", "tests", "debug", "rea"],
        )
        self.assertTrue(all(a["source"] == "builtin" for a in reg["applications"]))

    def test_contract_file_loaded_when_valid_and_falls_back_when_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            cpath = Path(td) / "apps-registry.v1.json"
            cpath.write_text(json.dumps({
                "schema_version": "1.0.0",
                "namespace": "hx",
                "applications": [
                    {
                        "id": "mail",
                        "name": "Hermes Mail",
                        "window": "hx:mail",
                        "cli_subcommand": "mail",
                        "executable": "hxmail",
                        "launch_command": "hxmail",
                        "mode": "permanent",
                        "aux_role": True,
                        "summary": "Mail",
                        "requirements": ["hxmail"],
                        "help": "Help",
                    }
                ],
            }), encoding="utf-8")
            with mock.patch.object(registry, "contract_path", return_value=cpath):
                reg = registry.load_registry(include_dropins=False)
            self.assertEqual(len(reg["applications"]), 1)
            self.assertEqual(reg["applications"][0]["source"], "contract")

            cpath.write_text("{not valid json", encoding="utf-8")
            with mock.patch.object(registry, "contract_path", return_value=cpath):
                reg_fallback = registry.load_registry(include_dropins=False)
            self.assertEqual(len(reg_fallback["applications"]), 9)
            self.assertEqual(reg_fallback["applications"][0]["source"], "builtin")

    def test_resolve_executable_checks_which_and_local_bin(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tail"):
            self.assertEqual(registry.resolve_executable("tail"), "/usr/bin/tail")

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            exe = local_bin / "hxmail"
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            exe.chmod(0o755)
            with mock.patch("shutil.which", return_value=None), \
                 mock.patch("pathlib.Path.home", return_value=fake_home):
                self.assertEqual(registry.resolve_executable("hxmail"), str(exe))
                self.assertIsNone(registry.resolve_executable("nonexistent-tool"))

    def test_resolve_app_by_id_and_window(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"HERMES_HOME": td}):
                self.assertEqual(registry.resolve_app("processes")["window"], "hx:processes")
                self.assertEqual(registry.resolve_app("hx:processes")["id"], "processes")
                self.assertEqual(registry.resolve_app("mail")["window"], "hx:mail")
                self.assertEqual(registry.resolve_app("hx:mail")["id"], "mail")
                self.assertEqual(registry.resolve_app("Hermes")["id"], "hermes")
                self.assertEqual(registry.resolve_app("agents")["window"], "agents")
                self.assertIsNone(registry.resolve_app("does-not-exist"))


class TestDropinDiscovery(unittest.TestCase):
    def test_dropin_valid_and_malformed_handling(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            apps_d = home / "apps.d"
            apps_d.mkdir(parents=True)

            # Valid drop-in
            (apps_d / "01-custom.json").write_text(json.dumps({
                "id": "custom-monitor",
                "name": "Custom Monitor",
                "window": "hx:custom",
                "cli_subcommand": None,
                "executable": "python3",
                "launch_command": "python3 -m http.server",
                "mode": "on-demand",
                "aux_role": False,
                "summary": "Custom local monitor",
                "requirements": ["python3"],
                "help": "Run via launch",
            }), encoding="utf-8")

            # Malformed JSON
            (apps_d / "02-broken.json").write_text("{bad json", encoding="utf-8")

            # Invalid mode & missing fields
            (apps_d / "03-invalid-spec.json").write_text(json.dumps({
                "id": "bad-mode",
                "name": "Bad Mode",
                "window": "hx:bad",
                "executable": "python3",
                "launch_command": "python3",
                "mode": "always",
                "aux_role": "not-a-bool",
            }), encoding="utf-8")

            # Duplicate canonical ID
            (apps_d / "04-dup.json").write_text(json.dumps({
                "id": "mail",
                "name": "Dup Mail",
                "window": "hx:mail2",
                "executable": "hxmail",
                "launch_command": "hxmail",
                "mode": "permanent",
                "aux_role": True,
            }), encoding="utf-8")

            reg = registry.load_registry(home=home, include_dropins=True)
            ids = [a["id"] for a in reg["applications"]]
            self.assertIn("custom-monitor", ids)
            self.assertNotIn("bad-mode", ids)
            self.assertEqual(ids.count("mail"), 1)
            self.assertEqual(len(reg["warnings"]), 3)


class TestAppsAndLaunchCLI(unittest.TestCase):
    def test_apps_json_schema_and_filtering(self):
        def fake_resolve(exe):
            return f"/usr/bin/{exe}" if exe in ("tail", "hermes-tmux") else None

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"HERMES_HOME": td}), \
             mock.patch.object(registry, "resolve_executable", side_effect=fake_resolve):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["apps", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["schema_version"], "1.0.0")
            self.assertEqual(data["namespace"], "hx")
            self.assertEqual(len(data["applications"]), 9)
            for app in data["applications"]:
                for key in ("id", "window", "mode", "available", "executable_path",
                            "cli_command", "summary", "requirements", "help"):
                    self.assertIn(key, app)

            out_avail = io.StringIO()
            with redirect_stdout(out_avail):
                rc_avail = cli.main(["apps", "--json", "--available"])
            self.assertEqual(rc_avail, 0)
            avail_data = json.loads(out_avail.getvalue())
            self.assertTrue(all(a["available"] for a in avail_data["applications"]))
            self.assertEqual(
                {a["id"] for a in avail_data["applications"]},
                {"agents", "processes", "logs", "tests", "debug"},
            )

            out_all = io.StringIO()
            with redirect_stdout(out_all):
                rc_all = cli.main(["apps", "--json", "--all", "--available"])
            self.assertEqual(rc_all, 0)
            self.assertEqual(len(json.loads(out_all.getvalue())["applications"]), 9)

    def test_apps_human_output_includes_warnings_on_stderr(self):
        with tempfile.TemporaryDirectory() as td:
            apps_d = Path(td) / "apps.d"
            apps_d.mkdir(parents=True)
            (apps_d / "broken.json").write_text("[]", encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"HERMES_HOME": td}), \
                 redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(["apps"])
            self.assertEqual(rc, 0)
            self.assertIn("hx:processes", out.getvalue())
            self.assertIn("warning:", err.getvalue())

    def test_launch_unknown_app_exits_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.main(["launch", "nonexistent-app"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown app", err.getvalue())
        self.assertIn("processes", err.getvalue())

    def test_launch_aux_delegates_by_id_and_window_name(self):
        calls = []

        def fake_cmd_aux(args):
            calls.append((args.role, getattr(args, "run", None)))
            return 0

        with mock.patch.object(cli, "cmd_aux", side_effect=fake_cmd_aux):
            self.assertEqual(cli.main(["launch", "processes"]), 0)
            self.assertEqual(cli.main(["launch", "hx:processes"]), 0)
            self.assertEqual(cli.main(["launch", "hx:mail"]), 0)

        self.assertEqual(calls, [("processes", False), ("processes", False), ("mail", False)])

    def test_launch_agents_calls_up_and_selects_window(self):
        with mock.patch.object(cli, "cmd_up", return_value=0) as m_up, \
             mock.patch.object(cli.gate, "enabled", return_value=True), \
             mock.patch.object(cli.tmuxio, "in_tmux", return_value=True), \
             mock.patch.object(cli.tmuxio, "session_key", return_value="k1"), \
             mock.patch.object(cli.watch, "read_layout", return_value={"workers_window": "@9"}), \
             mock.patch.object(cli.tmuxio, "window_exists", return_value=True), \
             mock.patch.object(cli.tmuxio, "select_window", return_value=True) as m_sel:
            rc = cli.main(["launch", "agents"])
        self.assertEqual(rc, 0)
        m_up.assert_called_once()
        m_sel.assert_called_once_with("@9")

    def test_launch_hermes_outside_and_inside_tmux(self):
        out = io.StringIO()
        with mock.patch.object(cli.tmuxio, "in_tmux", return_value=False), \
             redirect_stdout(out):
            rc = cli.main(["launch", "hermes"])
        self.assertEqual(rc, 0)
        self.assertIn("hermes", out.getvalue())

        out_in = io.StringIO()
        with mock.patch.object(cli.tmuxio, "in_tmux", return_value=True), \
             mock.patch.object(cli.tmuxio, "current_session_id", return_value="$1"), \
             mock.patch.object(cli.tmuxio, "find_window_by_name", return_value=None), \
             mock.patch.object(registry, "resolve_executable", return_value="/usr/local/bin/hermes"), \
             mock.patch.object(cli.tmuxio, "run", return_value=(0, "@42\n")) as m_run, \
             mock.patch.object(cli.tmuxio, "select_window", return_value=True) as m_sel, \
             redirect_stdout(out_in):
            rc_in = cli.main(["launch", "hermes"])
        self.assertEqual(rc_in, 0)
        self.assertIn("opened Hermes", out_in.getvalue())
        m_run.assert_called_once()
        m_sel.assert_called_once_with("@42")


if __name__ == "__main__":
    unittest.main()
