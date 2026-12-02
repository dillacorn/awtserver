"""Pilot lifecycle tests: temporary files and mocked host commands only."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_pilot as pilot


class PilotTests(unittest.TestCase):
    def test_preview_and_guard_precede_any_writes(self):
        with patch.object(pilot, "install") as install, \
                patch.object(pilot, "lifecycle_lock") as lock, \
                patch.object(pilot, "apply_guard", side_effect=ValueError("blocked")) as guard, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pilot.main(["install"]), 0)
            guard.assert_not_called()
            for command in ("install", "update", "start", "stop", "uninstall", "reinstall"):
                self.assertEqual(pilot.main([command, "--apply", "--confirm-vm"]), 1)
            self.assertEqual(guard.call_count, 6)
            install.assert_not_called()
            lock.assert_not_called()

    def test_direct_lifecycle_calls_fail_before_host_access(self):
        with patch.object(pilot, "apply_guard", side_effect=ValueError("blocked")), \
                patch.object(pilot, "require_fresh") as fresh, \
                patch.object(pilot, "require_installed") as installed, \
                patch.object(pilot, "run") as run:
            for operation in (pilot.install, pilot.update, pilot.start, pilot.stop, pilot.uninstall, pilot.reinstall):
                with self.assertRaisesRegex(ValueError, "blocked"):
                    operation(confirmed=True)
            fresh.assert_not_called()
            installed.assert_not_called()
            run.assert_not_called()

    def test_exclusive_creation_preserves_existing_files_and_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "file"
            pilot.create_file(path, b"original")
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            with self.assertRaises(FileExistsError):
                pilot.create_file(path, b"new")
            link = Path(td) / "link"
            link.symlink_to(path)
            with self.assertRaises(FileExistsError):
                pilot.create_file(link, b"new")
            self.assertEqual(path.read_bytes(), b"original")

    def test_existing_destination_refused_before_account_creation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code, state, units = root / "code", root / "state", root / "units"
            code.mkdir()
            with patch.multiple(pilot, CODE=code, STATE=state, UNITS=units), \
                    patch.object(pilot, "trusted_directory"), patch.object(pilot, "apply_guard"), \
                    patch.object(pilot, "run") as run:
                with self.assertRaisesRegex(ValueError, "Existing pilot path"):
                    pilot.install(confirmed=True)
                run.assert_not_called()

    def test_loaded_unit_override_rejected(self):
        valid = {"Id": pilot.SERVICE, "Names": pilot.SERVICE, "LoadState": "loaded",
                 "FragmentPath": str(pilot.UNITS / pilot.SERVICE), "DropInPaths": "",
                 "NeedDaemonReload": "no"}
        with patch.object(pilot, "unit_info", return_value=valid):
            self.assertEqual(pilot.require_unit(pilot.SERVICE), valid)
        for changes in ({"DropInPaths": "/unexpected.conf"}, {"NeedDaemonReload": "yes"},
                        {"FragmentPath": "/unexpected.service"}, {"Names": "alias"}):
            with patch.object(pilot, "unit_info", return_value={**valid, **changes}):
                with self.assertRaises(ValueError):
                    pilot.require_unit(pilot.SERVICE)

    def test_failed_smoke_check_never_enables_timer(self):
        with patch.object(pilot, "require_installed"), patch.object(pilot, "apply_guard"), \
                patch.object(pilot, "run", side_effect=subprocess.CalledProcessError(1, "systemctl")) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                pilot.start(confirmed=True)
            run.assert_called_once_with("/usr/bin/systemctl", "start", pilot.SERVICE)
        with patch.object(pilot, "require_installed"), patch.object(pilot, "apply_guard"), \
                patch.object(pilot, "run") as run, \
                patch.object(pilot, "require_unit", return_value={"Result": "exit-code", "ExecMainStatus": "1"}):
            with self.assertRaises(ValueError):
                pilot.start(confirmed=True)
            run.assert_called_once_with("/usr/bin/systemctl", "start", pilot.SERVICE)

    def test_program_update_preserves_units_and_history(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code, state, units = root / "code", root / "state", root / "units"
            for path in (code, state, units):
                path.mkdir()
            history = state / "history"
            history.write_bytes(b"preserved ledger")
            with patch.multiple(pilot, CODE=code, STATE=state, UNITS=units), \
                    patch.object(pilot, "apply_guard"), \
                    patch.object(pilot, "trusted_directory"), \
                    patch.object(pilot, "trusted_bytes", side_effect=lambda path: path.read_bytes()), \
                    patch.object(pilot, "verify_state"), \
                    patch.object(pilot, "require_unit", return_value={
                        "ActiveState": "inactive", "UnitFileState": "disabled"}), \
                    patch.object(pilot, "run") as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                old = {pilot.MODULE: b"old", pilot.SERVICE: b"service", pilot.TIMER: b"timer"}
                for name, path in pilot.destinations((pilot.MODULE,)).items():
                    path.write_bytes(old[name])
                marker = {"format": 1, "files": {name: pilot.digest(raw) for name, raw in old.items()}}
                (code / pilot.MARKER).write_text(json.dumps(marker))
                candidate = {**{name: b"new" for name in pilot.MONITOR_MODULES},
                             pilot.SERVICE: old[pilot.SERVICE], pilot.TIMER: old[pilot.TIMER]}
                with patch.object(pilot, "source_payloads", return_value=candidate):
                    pilot.update(confirmed=True)
                    self.assertEqual((code / pilot.MODULE).read_bytes(), b"new")
                    self.assertEqual(pilot.require_installed()["files"][pilot.MODULE], pilot.digest(b"new"))
                    self.assertEqual(pilot.require_installed()["format"], 2)
                    self.assertEqual({p.name for p in code.iterdir()},
                                     set(pilot.MONITOR_MODULES) | {pilot.MARKER})
                    self.assertFalse(any(path.exists() for path in pilot.update_paths()))
                    self.assertEqual(history.read_bytes(), b"preserved ledger")
                    self.assertEqual((units / pilot.SERVICE).read_bytes(), b"service")
                    self.assertEqual((units / pilot.TIMER).read_bytes(), b"timer")
                    pilot.update(confirmed=True)  # idempotent
                    self.assertFalse(any(path.exists() for path in pilot.update_paths()))
                run.assert_not_called()

    def test_update_refuses_units_active_state_or_modified_program(self):
        with patch.object(pilot, "apply_guard"), \
                patch.object(pilot, "require_installed", return_value={
                    "format": 1, "files": {pilot.MODULE: pilot.digest(b"old"),
                        pilot.SERVICE: pilot.digest(b"service"), pilot.TIMER: pilot.digest(b"timer")}}), \
                patch.object(pilot, "source_payloads", return_value={
                    pilot.MODULE: b"new", pilot.SERVICE: b"changed", pilot.TIMER: b"timer"}), \
                patch.object(pilot, "update_paths") as paths:
            with self.assertRaisesRegex(ValueError, "Unit changes"):
                pilot.update(confirmed=True)
            paths.assert_not_called()
        with patch.object(pilot, "require_unit", return_value={"ActiveState": "active"}):
            with self.assertRaisesRegex(ValueError, "Stop the pilot"):
                pilot.require_stopped()
        with patch.object(pilot, "require_unit", return_value={
                "ActiveState": "inactive", "UnitFileState": "enabled"}):
            with self.assertRaisesRegex(ValueError, "Disable the pilot"):
                pilot.require_stopped()
        with patch.object(pilot, "apply_guard"), \
                patch.object(pilot, "require_installed", side_effect=ValueError("Managed file changed")), \
                patch.object(pilot, "source_payloads") as payload:
            with self.assertRaisesRegex(ValueError, "Managed file changed"):
                pilot.update(confirmed=True)
            payload.assert_not_called()

    def test_interrupted_update_blocks_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(pilot, "CODE", Path(td) / "code"), \
                    patch.object(pilot, "apply_guard"), \
                    patch.object(pilot, "run") as run:
                stage, previous = pilot.update_paths()
                for path in (stage, previous):
                    path.mkdir()
                    for operation in (pilot.install, pilot.update, pilot.start, pilot.stop, pilot.uninstall, pilot.reinstall):
                        with self.assertRaisesRegex(ValueError, "Interrupted pilot update"):
                            operation(confirmed=True)
                    path.rmdir()
                run.assert_not_called()

    def test_uninstall_preserves_state_and_refuses_unverified_stop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code, state, units = root / "code", root / "state", root / "units"
            for path in (code, state, units):
                path.mkdir()
            (state / "history").write_text("preserve")
            with patch.multiple(pilot, CODE=code, STATE=state, UNITS=units), \
                    patch.object(pilot, "apply_guard"):
                for path in (*pilot.destinations().values(), code / pilot.MARKER):
                    path.write_text("managed")
                with patch.object(pilot, "stop", side_effect=ValueError("blocked")):
                    with self.assertRaises(ValueError):
                        pilot.uninstall(confirmed=True)
                self.assertTrue((code / pilot.MODULE).exists())
                payloads = {name: b"managed" for name in pilot.destinations()}
                files = {name: pilot.digest(data) for name, data in payloads.items()}
                marker = {"format": 2, "files": files}
                (code / pilot.MARKER).write_text(json.dumps(marker))
                absent = {"LoadState": "not-found", "ActiveState": "inactive"}
                with patch.object(pilot, "stop"), \
                        patch.object(pilot, "trusted_directory"), \
                        patch.object(pilot, "trusted_bytes", side_effect=lambda path: path.read_bytes()), \
                        patch.object(pilot, "verify_state"), \
                        patch.object(pilot, "require_unit", return_value={
                            "ActiveState": "inactive", "UnitFileState": "disabled"}), \
                        patch.object(pilot, "source_payloads", return_value=payloads), \
                        patch.object(pilot, "run") as run, \
                        patch.object(pilot, "unit_info", return_value=absent), \
                        contextlib.redirect_stdout(io.StringIO()):
                    pilot.uninstall(confirmed=True)
                    self.assertFalse(code.exists())
                    receipt = pilot.retained_path().read_bytes()
                    self.assertEqual(receipt, pilot.retained_record(files))
                    self.assertEqual((state / "history").read_text(), "preserve")
                    with self.assertRaisesRegex(ValueError, "Retained-state"):
                        pilot.install(confirmed=True)
                    with patch.object(pilot, "source_payloads", return_value={
                            **payloads, pilot.SERVICE: b"modified"}):
                        with self.assertRaisesRegex(ValueError, "identity or unit"):
                            pilot.reinstall(confirmed=True)
                    self.assertFalse(code.exists())
                    self.assertEqual(pilot.retained_path().read_bytes(), receipt)
                    pilot.reinstall(confirmed=True)
                    self.assertFalse(pilot.retained_path().exists())
                    self.assertEqual(pilot.require_installed(), marker)
                    self.assertEqual((state / "history").read_text(), "preserve")
                    self.assertEqual(run.call_args_list[0].args, ("/usr/bin/systemctl", "daemon-reload"))
                    self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
