"""Offline checks for the disposable pilot's typed timer evidence."""
import contextlib
import io
import subprocess
import unittest
from unittest.mock import patch

import pilot_migration_vm_acceptance as vm


class PilotMigrationEvidenceTests(unittest.TestCase):
    def test_exact_typed_timestamp(self):
        for raw, expected in ((b"t 0\n", 0), (b"t 123456\n", 123456)):
            with patch.object(vm.pilot, "require_unit") as unit, \
                    patch.object(vm.time, "monotonic_ns", return_value=200000000), \
                    patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0, raw)) as run:
                self.assertEqual(vm.timer_stamp(), expected)
                unit.assert_called_once_with(vm.pilot.TIMER)
                self.assertEqual(run.call_args.args, (
                    "/usr/bin/busctl", "--system", "--no-pager", "--timeout=5s",
                    "get-property", "org.freedesktop.systemd1",
                    "/org/freedesktop/systemd1/unit/awtserver_2dagent_2dmonitor_2etimer",
                    "org.freedesktop.systemd1.Timer", "LastTriggerUSecMonotonic"))

    def test_reject_untyped_future_and_malformed_timestamp(self):
        for raw in (b"2min 1s\n", b"123\n", b"s \"123\"\n", b"t -1\n",
                    b"t 01\n", b"t 18446744073709551616\n",
                    b"t 200001\n", b"t 1\nextra\n", b""):
            with self.subTest(raw=raw), patch.object(vm.pilot, "require_unit"), \
                    patch.object(vm.time, "monotonic_ns", return_value=200000000), \
                    patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0, raw)):
                with self.assertRaises(ValueError):
                    vm.timer_stamp()

    def test_wait_requires_post_trigger_completion(self):
        rows = [{"kind": "failure_or_warning"},
                {"kind": "unit_failed", "target": vm.recovery.UNIT}]
        with patch.object(vm, "timer_stamp", side_effect=[100, 110, 110]), \
                patch.object(vm, "monotonic_stamp", side_effect=[99, 120]), \
                patch.object(vm.time, "sleep"), \
                patch.object(vm, "wait_idle") as idle, \
                patch.object(vm, "events", return_value=rows) as events, \
                contextlib.redirect_stdout(io.StringIO()):
            vm.wait_for_tick(100)
            idle.assert_called_once()
            events.assert_called_once()

    def test_wait_idle_rejects_unsuccessful_inactive(self):
        with patch.object(vm.pilot, "require_unit", return_value={
                "ActiveState": "inactive", "Result": "exit-code", "ExecMainStatus": "1"}):
            with self.assertRaises(ValueError):
                vm.wait_idle()


if __name__ == "__main__":
    unittest.main()
