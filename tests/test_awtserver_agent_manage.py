"""Agent management shares guarded lifecycle and typed enrollment."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_manage as manage
import awtserver_agent_pilot as pilot
import awtserver_tui as tui


class ManagementTests(unittest.TestCase):
    def test_previews_and_fixed_dispatch(self):
        with patch.object(pilot, "main") as backend, contextlib.redirect_stdout(io.StringIO()):
            for action in manage.ACTIONS:
                self.assertEqual(manage.developer_main([action]), 0)
            backend.assert_not_called()
            backend.return_value = 0
            self.assertEqual(manage.developer_main(["enable", "--apply", "--confirm-vm"]), 0)
            backend.assert_called_once_with(["start", "--apply", "--confirm-vm"])

    def test_omv_route_requires_explicit_confirmation_and_preserves_vm_route(self):
        with patch.object(manage, "is_omv_target", return_value=True), \
                patch.object(manage, "omv_backend") as backend, \
                patch.object(pilot, "main", return_value=0) as vm, \
                contextlib.redirect_stdout(io.StringIO()):
            backend.return_value.preview.return_value = {"apply": False}
            backend.return_value.apply.return_value = {"outcome": "enabled"}
            self.assertEqual(manage.developer_main(["enable"]), 0)
            backend.return_value.preview.assert_called_once_with("enable")
            self.assertEqual(manage.developer_main(["enable", "--apply", "--confirm-omv"]), 0)
            backend.return_value.apply.assert_called_once_with("enable", confirmed=True)
            vm.assert_not_called()
            self.assertEqual(manage.developer_main(["enable", "--apply", "--confirm-vm"]), 0)
            vm.assert_called_once_with(["start", "--apply", "--confirm-vm"])

    def test_optional_omv_lifecycle_dispatch(self):
        with patch.object(manage, "is_omv_target", return_value=True), \
                patch.object(manage, "omv_backend") as backend, \
                contextlib.redirect_stdout(io.StringIO()):
            backend.return_value.optional_preview.return_value = {"apply": False}
            backend.return_value.optional_apply.return_value = {"outcome": "disabled"}
            args = ["disable", "--component", "mcp"]
            self.assertEqual(manage.developer_main(args), 0)
            backend.return_value.optional_preview.assert_called_once_with("mcp", "disable")
            backend.return_value.optional_apply.assert_not_called()
            self.assertEqual(manage.developer_main(args + ["--apply", "--confirm-omv"]), 0)
            backend.return_value.optional_apply.assert_called_once_with("mcp", "disable", confirmed=True)

    def test_fresh_omv_install_requires_explicit_apply(self):
        with patch.object(manage, "is_omv_target", return_value=True), \
                patch.object(manage, "omv_backend") as backend, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            args = ["install", "--policy-file", "/synthetic/enrollment.json"]
            self.assertEqual(manage.developer_main(args), 1)
            backend.return_value.apply.assert_not_called()
            backend.return_value.apply.return_value = {"outcome": "installed_disabled"}
            self.assertEqual(manage.developer_main(args + ["--apply", "--confirm-omv"]), 0)
            backend.return_value.apply.assert_called_once_with(
                "install", confirmed=True, source=Path("/synthetic/enrollment.json"))

    def test_policy_exact_selection(self):
        policy = manage.configuration("systemd", ["app.service"])
        self.assertEqual(policy["scheduled-observation.json"]["legacy_aio"], False)
        self.assertEqual(policy["systemd-observation.json"]["units"], ["app.service"])
        self.assertEqual(manage.configuration("aio", [])["scheduled-observation.json"]["checks"], [])
        for mode, units in (("aio", ["app.service"]), ("systemd", []),
                            ("systemd", ["app.service", "app.service"]), ("systemd", ["/private"])):
            with self.assertRaises(ValueError):
                manage.configuration(mode, units)

    def test_guard_precedes_configuration_access(self):
        with patch.object(pilot, "apply_guard", side_effect=ValueError("guard")), \
                patch.object(pilot, "lifecycle_lock") as lock:
            with self.assertRaises(ValueError):
                manage.configure("systemd", ["app.service"], confirmed=True)
            lock.assert_not_called()

    def test_new_configuration_and_foreign_policy_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "agent"
            def read(path):
                import json
                return json.loads(path.read_text())
            with patch.object(manage, "CONFIG", config), \
                    patch.object(pilot, "apply_guard"), \
                    patch.object(pilot, "lifecycle_lock", return_value=contextlib.nullcontext()), \
                    patch.object(pilot, "require_installed", return_value={"format": 2}), \
                    patch.object(pilot, "require_stopped"), \
                    patch.object(pilot, "trusted_directory"), \
                    patch.object(manage.native, "read_snapshot_data", side_effect=read):
                self.assertFalse(manage.configure("systemd", ["app.service"], confirmed=True)["timer_started"])
                original = {p.name: p.read_bytes() for p in config.iterdir()}
                manage.configure("systemd", ["app.service"], confirmed=True)
                with self.assertRaises(ValueError):
                    manage.configure("systemd", ["other.service"], confirmed=True)
                self.assertEqual({p.name: p.read_bytes() for p in config.iterdir()}, original)

    def test_status_unknown_and_fixed_systemctl_target(self):
        with patch.object(manage.subprocess, "run", side_effect=OSError("private sentinel")) as run:
            self.assertEqual(manage.unit_status("awtserver-notify.timer")["active"], "unknown")
            self.assertEqual(run.call_args.args[0][-1], "awtserver-notify.timer")
            with self.assertRaises(ValueError):
                manage.unit_status("unrelated.service")

    def test_public_status_is_concise_and_json_opt_in(self):
        components = {}
        for key, units in manage.COMPONENTS.items():
            components[key] = {unit: {"load":"loaded", "active":"active",
                                     "enabled":"enabled", "result":"success"} for unit in units}
        report = {"components": components, "execution_authorized":False}
        with patch.object(manage, "status", return_value=report), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(manage.main(["status"]), 0)
            self.assertIn("Notifications: Enabled", output.getvalue())
            self.assertNotIn("execution_authorized", output.getvalue())
        with patch.object(manage, "status", return_value=report), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(manage.main(["status", "--json"]), 0)
            self.assertEqual(manage.json.loads(output.getvalue()), report)

    def test_public_commands_confirm_once_and_refuse_nonroot(self):
        with patch.object(manage.os, "geteuid", return_value=0), \
                patch.object(manage, "is_omv_target", return_value=True), \
                patch.object(manage.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="y") as confirm, \
                patch.object(manage, "execute", return_value="Agent enabled.") as apply, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(manage.main(["enable"]), 0)
            confirm.assert_called_once()
            apply.assert_called_once_with("enable")
            self.assertEqual(output.getvalue().strip(), "Agent enabled.")
        with patch.object(manage.os, "geteuid", return_value=1000), \
                patch.object(manage, "execute") as apply, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(manage.main(["disable"]), 1)
            apply.assert_not_called()

    def test_tui_uses_guarded_backend_and_requires_root(self):
        with patch.dict(os.environ, {"AWTSERVER_TUI_TEST_MODE": "1"}), \
                patch.object(tui, "agent_backend") as backend:
            self.assertIn("disabled", tui.apply_agent_action("install"))
            backend.assert_not_called()
        with patch.dict(os.environ, {"AWTSERVER_TUI_TEST_MODE": "0"}), \
                patch.object(tui.os, "geteuid", return_value=1000), \
                patch.object(tui, "agent_backend") as backend:
            self.assertIn("Requires root", tui.apply_agent_action("install"))
            backend.assert_not_called()
        with patch.dict(os.environ, {"AWTSERVER_TUI_TEST_MODE": "0"}), \
                patch.object(tui.os, "geteuid", return_value=0), \
                patch.object(manage, "execute", return_value="Agent disabled.") as run:
            self.assertEqual(tui.apply_agent_action("disable"), "Agent disabled.")
            run.assert_called_once_with("disable")
            with self.assertRaises(ValueError):
                tui.apply_agent_action("history:configure")


if __name__ == "__main__":
    unittest.main()
