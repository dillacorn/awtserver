"""Systemd collector and live-to-model handoff contract tests."""
import sys
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_services as service
import awtserver_agent_diagnostics as diag


def sample(unit="example.service", state="failed", result="exit-code"):
    return dict(Id=unit, LoadState="loaded", ActiveState=state,
                SubState="failed" if state == "failed" else "running", Result=result,
                StateChangeTimestampMonotonic="12345", InvocationID="a"*32)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        uid = patch.object(service.os, "geteuid", return_value=65534)
        uid.start()
        self.addCleanup(uid.stop)

    def test_exact_systemctl_read(self):
        raw = "\n".join(f"{k}={v}" for k,v in sample().items()).encode()
        with patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([],0,raw)) as run:
            self.assertEqual(service.read_unit("example.service"), sample())
        args, kwargs = run.call_args
        self.assertEqual(args[0][-2:], ["--", "example.service"])
        self.assertEqual(args[0][0], "/usr/bin/systemctl")
        self.assertIn("show", args[0])
        self.assertIn("--all", args[0])
        self.assertEqual(kwargs["timeout"], 5)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn("DBUS_SYSTEM_BUS_ADDRESS", kwargs["env"])

    def test_invalid_identity_and_malformed_output(self):
        for changes in (dict(Id="other.service"), dict(LoadState="not-found"),
                        dict(ActiveState="bad"), dict(Result="arbitrary secret"),
                        dict(InvocationID="x")):
            raw = "\n".join(f"{k}={v}" for k,v in (sample() | changes).items()).encode()
            with self.assertRaises(ValueError):
                service.parse_show(raw, "example.service")
        with self.assertRaises(ValueError):
            service.parse_show(b"x"*4097, "example.service")
        for unit in ("--all", "*.service", "a/b.service", "foo@.service"):
            with self.assertRaises(ValueError):
                service.read_unit(unit)
        with patch.object(service.os, "geteuid", return_value=0):
            with self.assertRaises(ValueError):
                service.observe("example.service")

    def test_active_and_inactive_do_not_infer(self):
        for state in ("active", "inactive", "activating", "deactivating"):
            with patch.object(service, "read_unit", return_value=sample(state=state, result="success")):
                report = service.observe("example.service", "no")
            self.assertFalse(report["inference_eligible"])
            self.assertIsNone(report["diagnostic_evidence"])
            self.assertFalse(report["application_health_verified"])

    def test_unresolved_failure_handoff(self):
        with patch.object(service, "read_unit", return_value=sample()):
            report = service.observe("example.service", "no")
        self.assertTrue(report["inference_eligible"])
        e = report["diagnostic_evidence"]
        self.assertEqual(diag.validate(e, int(time.time())), e)
        self.assertEqual(e["dependency"], "unknown")
        self.assertEqual(e["dependency_unit_state"], "not_configured")
        self.assertEqual(e["unit_result"], "exit-code")
        self.assertEqual(e["restart"], "unknown")
        req = diag.request_for(e, diag.candidates(e), thinking=False)
        self.assertIn("unit_result=exit-code", req["messages"][1]["content"])
        self.assertNotIn("example.service", str(req))
        self.assertFalse(report["execution_authorized"])

    def test_maintenance_and_known_resource_issue_skip_model(self):
        for maintenance, result in (("unknown", "exit-code"), ("yes", "exit-code"),
                                    ("no", "oom-kill"), ("no", "resources"), ("no", "success"), ("no", "unknown")):
            with patch.object(service, "read_unit", return_value=sample(result=result)):
                report = service.observe("example.service", maintenance)
            self.assertFalse(report["inference_eligible"])

    def test_dependency_failure_is_not_network_reachability(self):
        target = sample()
        dep = sample("dependency.service")
        with patch.object(service, "read_unit", side_effect=[target,dep,target,dep]):
            report = service.observe("example.service", "no", "dependency.service")
        self.assertFalse(report["inference_eligible"])
        self.assertEqual(report["diagnostic_evidence"]["dependency"], "unknown")
        self.assertEqual(report["baseline"]["hypothesis"], "dependency_unit_failed")
        self.assertEqual(report["baseline"]["next_check"], "dependency_health")

    def test_dependency_unknown_or_changed_and_failed_probe(self):
        target = sample()
        dep = sample("dependency.service", "activating", "success")
        with patch.object(service, "read_unit", side_effect=[target,dep,target,dep]):
            self.assertFalse(service.observe("example.service","no","dependency.service")["inference_eligible"])
        with patch.object(service, "read_unit", side_effect=[target,target | {"InvocationID":"b"*32}]):
            report = service.observe("example.service","no")
            self.assertEqual(report["reason"], "state_changed_during_observation")
            self.assertFalse(report["inference_eligible"])
        with patch.object(service, "read_unit", side_effect=subprocess.TimeoutExpired("systemctl",5)):
            report = service.observe("example.service","no")
            self.assertEqual(report["reason"], "observation_unavailable")
            self.assertFalse(report["inference_eligible"])

    def test_worker_independently_blocks_uncertain_unit_evidence(self):
        with patch.object(service, "read_unit", return_value=sample()):
            evidence = service.observe("example.service", "no")["diagnostic_evidence"]
        with patch.object(diag, "local_diagnosis") as model:
            for state in ("unknown", "inactive", "activating", "failed"):
                result = diag.assess(evidence | {"dependency_unit_state": state}, True)
                self.assertEqual(result["model_status"], "not_needed")
            model.assert_not_called()

    def test_unit_evidence_cannot_be_arbitrary_or_partial(self):
        with patch.object(service, "read_unit", return_value=sample()):
            e = service.observe("example.service","no")["diagnostic_evidence"]
        for changes in (dict(unit_result="shell"), dict(dependency_unit_state="secret"), dict(health="healthy"),
                        dict(dependency="reachable")):
            with self.assertRaises(ValueError):
                diag.validate(e | changes, int(time.time()))
        e.pop("unit_result")
        with self.assertRaises(ValueError):
            diag.validate(e, int(time.time()))


if __name__ == "__main__":
    unittest.main()
