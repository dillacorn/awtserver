"""Root receipt acceptance: isolated disposable CI only; all systemd writes mocked."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_recovery_vm as recovery


def sample(active=False):
    return {"boot": "fixture-boot", "fragment_sha256": "f"*64,
            "unit": {"ActiveState": "active" if active else "failed",
                     "SubState": "running" if active else "failed",
                     "Result": "success" if active else "signal",
                     "MainPID": "123" if active else "0",
                     "InvocationID": ("b" if active else "a")*32}}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="awtserver-recovery-test-", dir="/run")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 10000
        for target, name, kw in (
                (recovery, "STATE", dict(new=self.directory)),
                (recovery, "guard", dict()),
                (recovery, "snapshot", dict(return_value=sample())),
                (recovery.time, "time", dict(side_effect=lambda: self.now)),
                (recovery.subprocess, "run", dict(return_value=subprocess.CompletedProcess([], 0))),
                (recovery.os, "kill", dict())):
            mock = patch.object(target, name, **kw)
            value = mock.start()
            setattr(self, name, value)
            self.addCleanup(mock.stop)

    def prepare(self):
        nonce = recovery.propose(True)["nonce"]
        recovery.approve(nonce, True)
        return nonce

    def test_local_approval_one_attempt_and_independent_postcheck(self):
        nonce = self.prepare()
        self.snapshot.side_effect = [sample(), sample(), sample(True), sample(True)]
        result = recovery.execute(nonce, True)
        self.assertEqual(result["status"], "fixture_running_observed")
        self.assertFalse(result["application_health_verified"])
        self.assertFalse(result["incident_closure_authorized"])
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0][-3:], ["start", "--", recovery.UNIT])
        self.kill.assert_called_once_with(123, 0)
        with self.assertRaises(ValueError):
            recovery.execute(nonce, True)
        self.assertEqual(self.run.call_count, 1)

    def test_unapproved_wrong_nonce_and_expired(self):
        nonce = recovery.propose(True)["nonce"]
        with self.assertRaises(OSError):
            recovery.execute(nonce, True)
        with self.assertRaises(ValueError):
            recovery.approve("0"*32, True)
        self.now += recovery.TTL
        with self.assertRaises(ValueError):
            recovery.approve(nonce, True)
        self.run.assert_not_called()

    def test_changed_state_or_boot_refused(self):
        nonce = self.prepare()
        self.snapshot.return_value = sample() | {"boot": "other"}
        with self.assertRaises(ValueError):
            recovery.execute(nonce, True)
        self.assertFalse(recovery.exists("attempt"))
        self.run.assert_not_called()

    def test_failed_postcheck_consumes_approval(self):
        nonce = self.prepare()
        self.assertEqual(recovery.execute(nonce, True)["status"], "uncertain_requires_review")
        with self.assertRaises(ValueError):
            recovery.execute(nonce, True)
        self.run.assert_called_once()

    def test_interrupted_attempt_consumes_approval(self):
        nonce = self.prepare()
        self.run.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            recovery.execute(nonce, True)
        self.assertTrue(recovery.exists("attempt"))
        self.assertFalse(recovery.exists("outcome"))
        with self.assertRaises(ValueError):
            recovery.execute(nonce, True)
        self.run.assert_called_once()

    def test_changed_state_after_claim_does_not_start(self):
        nonce = self.prepare()
        self.snapshot.side_effect = [sample(), sample(True)]
        self.assertEqual(recovery.execute(nonce, True)["status"], "uncertain_requires_review")
        self.run.assert_not_called()
        self.assertTrue(recovery.exists("attempt"))

    def test_unsafe_or_forged_receipt_refused(self):
        nonce = self.prepare()
        path = recovery.path_for("approval")
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            recovery.execute(nonce, True)
        path.chmod(0o600)
        data = json.loads(path.read_text())
        data["operator_uid"] = 65534
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            recovery.execute(nonce, True)
        self.run.assert_not_called()



if __name__ == "__main__":
    if (os.geteuid() != 0 or not Path("/.dockerenv").is_file()
            or os.path.lexists("/var/run/docker.sock")
            or Path("/etc/gitea-runner").exists()
            or Path("/etc/openmediavault").exists()):
        raise SystemExit("REFUSED: root receipt acceptance requires isolated non-OMV CI container")
    unittest.main()
