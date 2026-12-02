"""OMV core lifecycle: no host changes, credentials or real systemctl calls."""
from contextlib import nullcontext
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_omv_manage as m


class OmvLifecycleTests(unittest.TestCase):
    def test_optional_services_only_explicit_fixed_targets(self):
        for component in ("mcp", "legacy"):
            target = m.OPTIONAL[component][-1]
            with self.subTest(component=component), \
                    patch.object(m.r, "guard"), \
                    patch.object(m.r.pilot, "lifecycle_lock", return_value=nullcontext()), \
                    patch.object(m, "optional_preflight", return_value={target:{
                        "UnitFileState":"enabled", "ActiveState":"active"}}), \
                    patch.object(m, "optional_state", return_value={
                        "UnitFileState":"disabled", "ActiveState":"inactive"}), \
                    patch.object(m, "wait_legacy_idle"), patch.object(m.r, "ctl") as ctl:
                report = m.optional_apply(component, "disable", confirmed=True)
                self.assertEqual(report["outcome"], "disabled")
                self.assertFalse(report["changes_core_timers"])
                ctl.assert_called_once_with("disable", "--now", "--", target)
        with patch.object(m.r, "guard") as guard:
            with self.assertRaises(ValueError):
                m.optional_apply("docker", "disable", confirmed=True)
            with self.assertRaises(ValueError):
                m.optional_apply("mcp", "uninstall", confirmed=True)
            guard.assert_not_called()

    def test_optional_guard_and_preflight_refuse_before_write(self):
        with patch.object(m.r, "guard", side_effect=ValueError("guard")), \
                patch.object(m, "optional_preflight") as preflight:
            with self.assertRaises(ValueError):
                m.optional_apply("mcp", "enable")
            preflight.assert_not_called()
        with patch.object(m.r, "guard"), \
                patch.object(m.r.pilot, "lifecycle_lock", return_value=nullcontext()), \
                patch.object(m, "optional_preflight", side_effect=ValueError("foreign")), \
                patch.object(m.r, "ctl") as ctl:
            with self.assertRaises(ValueError):
                m.optional_apply("mcp", "enable", confirmed=True)
            ctl.assert_not_called()

    def test_simple_lifecycle_coordinates_existing_components(self):
        with patch.object(m.r, "guard"), \
                patch.object(m, "installed_optional", return_value=["mcp", "legacy"]), \
                patch.object(m, "apply", return_value={"outcome":"disabled"}) as core, \
                patch.object(m, "optional_apply") as optional:
            self.assertEqual(m.manage("disable")["outcome"], "disabled")
            core.assert_called_once_with("disable", confirmed=True)
            self.assertEqual([call.args for call in optional.call_args_list],
                             [("mcp", "disable"), ("legacy", "disable")])

    def test_install_guides_fresh_setup_instead_of_requiring_json(self):
        with patch.object(m.r, "guard"), patch.object(m, "needs_setup", return_value=True), \
                patch.object(m, "guided_install", return_value={"outcome":"installed_disabled"}) as setup:
            self.assertEqual(m.manage("install")["outcome"], "installed_disabled")
            setup.assert_called_once_with()

    def test_fresh_policy_exact_enrollment(self):
        source = Path("/synthetic/enrollment.json")
        base = {"schema_version": 1, "containers": ["app", "init"],
                "expected_running": ["app"]}
        with patch.object(m.r.native, "read_snapshot_data", return_value=base):
            selected, policy = m.fresh_policy(source)
        self.assertEqual(selected, ("app", "init"))
        self.assertEqual(policy["docker"]["expected_running"], ["app"])
        self.assertTrue(policy["root"] and policy["resources"])
        self.assertFalse(policy["aio"] or policy["systemd"])
        for value in ({**base, "token": "synthetic-secret"},
                      {**base, "expected_running": ["unselected"]},
                      {**base, "containers": ["app", "app"]}):
            with patch.object(m.r.native, "read_snapshot_data", return_value=value):
                with self.assertRaises(ValueError):
                    m.fresh_policy(source)

    def test_fresh_install_guard_and_dispatch(self):
        source = Path("/synthetic/enrollment.json")
        with patch.object(m.r, "guard", side_effect=ValueError("guard")), \
                patch.object(m, "fresh_install") as fresh:
            with self.assertRaises(ValueError):
                m.apply("install", confirmed=False, source=source)
            fresh.assert_not_called()
        with patch.object(m.r, "guard"), \
                patch.object(m.r.pilot, "lifecycle_lock", return_value=nullcontext()), \
                patch.object(m, "fresh_install", return_value="installed_disabled") as fresh:
            self.assertEqual(m.apply("install", confirmed=True, source=source)["outcome"],
                             "installed_disabled")
            fresh.assert_called_once_with(source)
            with self.assertRaises(ValueError):
                m.apply("enable", confirmed=True, source=source)

    def test_fresh_collision_refuses_before_provisioning(self):
        with patch.object(m, "fresh_policy", return_value=(("app",), {})), \
                patch.object(m.r, "candidate", return_value={}), \
                patch.object(m, "fresh_preflight", side_effect=ValueError("collision")), \
                patch.object(m, "create_directory") as create, \
                patch.object(m.r.pilot, "run") as run:
            with self.assertRaises(ValueError):
                m.fresh_install(Path("/synthetic/enrollment.json"))
            create.assert_not_called()
            run.assert_not_called()

    def test_fresh_install_records_identity_and_does_not_start_timers(self):
        import tempfile
        from contextlib import ExitStack
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            receipt = root / "receipt"
            state = root / "state"
            status = root / "status"
            private = status / "private"
            config = private / "docker-config"
            selection = private / "selection.json"
            sources = root / "etc" / "sources.json"
            input_dir = root / "input"
            for obj, name, replacement in (
                (m, "FRESH", receipt), (m.r.sender, "STATE", state),
                (m.r.collector, "DIRECTORY", status), (m.r.collector, "PRIVATE", private),
                (m.r.collector, "CONFIG", config), (m.r.collector, "SELECTION", selection),
                (m.r.sender, "POLL_POLICY", sources), (m.r.observer, "NOTIFY_INPUT", input_dir)):
                stack.enter_context(patch.object(obj, name, replacement))
            stack.enter_context(patch.object(m, "fresh_preflight"))
            stack.enter_context(patch.object(m, "fresh_policy", return_value=(("app",), {"synthetic": True})))
            stack.enter_context(patch.object(m.r, "candidate", return_value={"sender/program.py": b"code"}))
            stack.enter_context(patch.object(m.r.identities, "dedicated_identity", side_effect=[(100, 100), (101, 101)]))
            stack.enter_context(patch.object(m, "create_directory", side_effect=lambda p,u,g,mode:p.mkdir(mode=mode)))
            run = stack.enter_context(patch.object(m.r.pilot, "run"))
            stack.enter_context(patch.object(m.r, "protected_policy", side_effect=lambda p,raw,g:p.write_bytes(raw)))
            install = stack.enter_context(patch.object(m, "install", return_value="reinstalled_disabled"))
            checked = stack.enter_context(patch.object(m, "fresh_enrolled"))
            ctl = stack.enter_context(patch.object(m.r, "ctl"))
            self.assertEqual(m.fresh_install(Path("/synthetic/enrollment.json")), "installed_disabled")
            record = m.json.loads((receipt / "plan.json").read_bytes())
            self.assertEqual(record["format"], 2)
            self.assertEqual(record["state_identity"], [state.stat().st_dev, state.stat().st_ino])
            self.assertEqual(record["selection_sha256"], m.r.pilot.digest(m.r.encode(["app"])))
            self.assertEqual(selection.stat().st_mode & 0o777, 0o600)
            self.assertEqual(install.call_args.args[1], "retained")
            self.assertEqual(len(run.call_args_list), 2)
            self.assertTrue(all(c.args[0] == "/usr/sbin/useradd" for c in run.call_args_list))
            checked.assert_called_once()
            ctl.assert_not_called()

    def test_fresh_enable_checks_transport_before_any_service_change(self):
        with patch.object(m, "timer_state", return_value=("disabled", "inactive")), \
                patch.object(m.r, "current_identities", return_value=(100, 100)), \
                patch.object(m.r, "validate_transport", side_effect=ValueError("no policy")), \
                patch.object(m.r, "ctl") as ctl:
            with self.assertRaises(ValueError):
                m.enable({"format": 2}, {})
            ctl.assert_not_called()

    def test_guard_precedes_all_access(self):
        with patch.object(m.r, "guard", side_effect=ValueError("guard")), \
                patch.object(m, "enrolled") as enrolled, patch.object(m.r, "ctl") as ctl:
            with self.assertRaises(ValueError):
                m.apply("enable", confirmed=False)
            enrolled.assert_not_called()
            ctl.assert_not_called()

    def test_actions_use_verified_layout_and_retain_independent_services(self):
        with patch.object(m.r, "guard"), \
                patch.object(m.r.pilot, "lifecycle_lock", return_value=nullcontext()), \
                patch.object(m, "enrolled", return_value=({}, {})), \
                patch.object(m, "layout", return_value="installed"), \
                patch.object(m, "install", return_value="adopted") as install, \
                patch.object(m, "enable") as enable, \
                patch.object(m, "disable") as disable, \
                patch.object(m, "uninstall") as uninstall:
            for action, result in (("install", "adopted"), ("enable", "enabled"),
                                   ("disable", "disabled"), ("uninstall", "uninstalled")):
                report = m.apply(action, confirmed=True)
                self.assertEqual(report["outcome"], result)
                self.assertTrue(report["independent_mcp_and_legacy_monitor_unchanged"])
                self.assertTrue(report["state_and_enrollment_preserved"])
            install.assert_called_once_with({}, "installed")
            enable.assert_called_once_with({}, {})
            disable.assert_called_once_with({})
            uninstall.assert_called_once_with({})

    def test_partial_layout_refuses_before_any_action(self):
        with patch.object(m.r.os.path, "lexists", side_effect=[True, False, True, True, True, True]), \
                patch.object(m, "verify_installed") as verify, patch.object(m, "verify_absent") as absent:
            with self.assertRaises(ValueError):
                m.layout({})
            verify.assert_not_called()
            absent.assert_not_called()

    def test_enable_observer_before_sender_and_refuse_bad_input(self):
        with patch.object(m, "timer_state", side_effect=[("disabled", "inactive"),
                ("disabled", "inactive")]), \
                patch.object(m.r, "wait_idle"), \
                patch.object(m.r, "checked_unit", return_value={"Result":"success","ExecMainStatus":"0"}), \
                patch.object(m.r, "verify_cutover", side_effect=ValueError("input")), \
                patch.object(m.r, "ctl") as ctl:
            data={"units/"+u:b"unit" for u in m.UNITS}
            with self.assertRaises(ValueError):
                m.enable({}, data)
            self.assertEqual([call.args for call in ctl.call_args_list], [
                ("start", "--", m.r.OBSERVER_UNITS[0]),
                ("enable", "--now", "--", m.r.OBSERVER_UNITS[1])])

    def test_retained_reinstall_and_uninstall_exact_files_only(self):
        import tempfile
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            base = Path(tmp)
            sender, observer, units = base/"sender", base/"observer", base/"units"
            units.mkdir()
            history = base/"history"
            history.write_bytes(b"synthetic-state")
            data = {"sender/module.py": b"# sender\n", "observer/module.py": b"# observer\n"}
            data.update({"units/"+unit: b"synthetic unit" for unit in m.UNITS})

            def exact(path, uid, gid, mode):
                self.assertTrue(path.is_dir())
                self.assertEqual(path.stat().st_mode & 0o777, mode)

            def checked(unit, raw):
                self.assertEqual((units/unit).read_bytes(), raw)
                return {"ActiveState": "inactive", "UnitFileState": "disabled"}

            def info(unit):
                return {"LoadState":"not-found", "ActiveState":"inactive"}

            def run(*args):
                return str(units)+"\n" if args[-1]=="unit-paths" else ""

            for target, name, kwargs in (
                (m, "PROGRAMS", dict(new=(("sender",sender,0o755),("observer",observer,0o700)))),
                (m.r, "UNIT_DIR", dict(new=units)),
                (m.r.pilot, "trusted_directory", {}),
                (m.r.pilot, "trusted_bytes", dict(side_effect=lambda p:p.read_bytes())),
                (m.r.identities, "exact_directory", dict(side_effect=exact)),
                (m.r, "checked_unit", dict(side_effect=checked)),
                (m.r, "unit_info", dict(side_effect=info)),
                (m.r.pilot, "run", dict(side_effect=run)),
                (m.r, "ctl", {}),
                (m.r, "wait_idle", {}),
                (m.r, "stopped_timer", {}),
                (m, "disable", {}),
            ):
                stack.enter_context(patch.object(target, name, **kwargs))
            self.assertEqual(m.layout(data), "retained")
            self.assertEqual(m.install(data, "retained"), "reinstalled_disabled")
            self.assertEqual(m.layout(data), "installed")
            extra = sender/"foreign"
            extra.write_bytes(b"preserve")
            with self.assertRaises(ValueError):
                m.layout(data)
            self.assertEqual(extra.read_bytes(), b"preserve")
            extra.unlink()
            m.uninstall(data)
            self.assertEqual(m.layout(data), "retained")
            self.assertFalse(sender.exists())
            self.assertFalse(observer.exists())
            self.assertEqual(list(units.iterdir()), [])
            self.assertEqual(history.read_bytes(), b"synthetic-state")

    def test_disable_notification_first_without_interrupting_worker(self):
        data={"units/"+u:b"unit" for u in m.UNITS}
        with patch.object(m, "timer_state"), \
                patch.object(m.r, "pause_verified") as pause, \
                patch.object(m.r, "ctl") as ctl, \
                patch.object(m.r, "stopped_timer"), patch.object(m.r, "wait_idle") as wait:
            m.disable(data)
            pause.assert_called_once_with(data)
            ctl.assert_called_once_with("disable", "--now", "--", m.r.OBSERVER_UNITS[1])
            wait.assert_called_once_with(m.r.OBSERVER_UNITS[0], b"unit", 55, allow_failed=True)


if __name__ == "__main__":
    unittest.main()
