"""One-time approval and exact fixture recovery policy, simulated systemd."""
from pathlib import Path
import sys
import subprocess
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_recovery_vm as recovery
from agent_vm_acceptance import fixture_quiescent


def sample(active=False):
    return {"boot": "fixture-boot", "fragment_sha256": "f"*64,
            "unit": {"ActiveState": "active" if active else "failed",
                     "SubState": "running" if active else "failed",
                     "Result": "success" if active else "signal",
                     "MainPID": "123" if active else "0",
                     "InvocationID": ("b" if active else "a")*32}}


class PolicyTests(unittest.TestCase):
    def test_typed_job_requires_zero_and_exact_object(self):
        for raw in (
                f'(uo) 0 "{recovery.UNIT_OBJECT}"\n'.encode("ascii"),
                b'(uo) 0 "/"\n'):
            with patch.object(recovery.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw)) as run:
                self.assertEqual(recovery.job_value(), "0")
                self.assertEqual(run.call_args.args[0], [
                    recovery.BUSCTL, "--system", "--no-pager", "--timeout=5s", "get-property",
                    "org.freedesktop.systemd1", recovery.UNIT_OBJECT,
                    "org.freedesktop.systemd1.Unit", "Job"])
        for raw in (
                b"", b"Job=0\n", b'(uo) 3 "/org/freedesktop/systemd1/job/3"\n',
                b'(uo) 0 "/foreign"\n', b'(uo) 0 "/"\nextra\n'):
            with self.subTest(raw=raw), patch.object(recovery.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], 0, raw)):
                with self.assertRaises(ValueError):
                    recovery.job_value()

    def test_show_rejects_identity_change_and_queries_typed_job(self):
        props = {"Id": recovery.UNIT, "Names": recovery.UNIT, "LoadState": "loaded",
                 "FragmentPath": str(recovery.FRAGMENT), "DropInPaths": "",
                 "NeedDaemonReload": "no", "ActiveState": "inactive",
                 "SubState": "dead", "Result": "success", "MainPID": "0",
                 "InvocationID": "", "StateChangeTimestampMonotonic": "0",
                 "Restart": "no", "Type": "exec", "User": "nobody"}
        def raw(values):
            return subprocess.CompletedProcess([], 0,
                "".join(f"{k}={v}\n" for k, v in values.items()).encode("ascii"))
        with patch.object(recovery.subprocess, "run", return_value=raw(props)), \
                patch.object(recovery, "job_value", return_value="0") as job:
            self.assertEqual(recovery.show(), props | {"Job": "0"})
            job.assert_called_once_with()
        for values in (props | {"NeedDaemonReload": "yes"}, props | {"User": "root"},
                       props | {"Job": "0"}, {k:v for k,v in props.items() if k != "Names"}):
            with patch.object(recovery.subprocess, "run", return_value=raw(values)), \
                    patch.object(recovery, "job_value") as job:
                with self.assertRaises(ValueError):
                    recovery.show()
                job.assert_not_called()

    def test_cleanup_requires_quiescence_preserves_failed_state(self):
        before = sample()
        before["unit"]["Job"] = "0"
        self.assertTrue(fixture_quiescent(before, before))
        inactive = {**before, "unit": {**before["unit"],
                    "ActiveState": "inactive", "SubState": "dead"}}
        self.assertTrue(fixture_quiescent(before, inactive))
        for changes in ({"MainPID": "42"}, {"Job": "3"},
                        {"ActiveState": "activating"}, {"InvocationID": "c"*32},
                        {"Result": "exit-code"}):
            with self.subTest(changes=changes):
                self.assertFalse(fixture_quiescent(before,
                    {**before, "unit": {**before["unit"], **changes}}))
        for changes in ({"boot": "different"}, {"fragment_sha256": "0"*64}):
            self.assertFalse(fixture_quiescent(before, {**before, **changes}))

    def test_guard_requires_existing_vm_guard(self):
        with patch.object(recovery, "apply_guard", side_effect=ValueError("blocked")):
            with self.assertRaises(ValueError):
                recovery.guard(True)

    def test_only_signal_failure_eligible(self):
        for result in ("oom-kill", "resources", "exit-code", "success"):
            value = sample()
            value["unit"]["Result"] = result
            self.assertFalse(recovery.failed(value))
        self.assertFalse(recovery.failed(sample(True)))
        self.assertTrue(recovery.failed(sample()))


if __name__ == "__main__":
    unittest.main()
