"""Worker orchestration tests with a real private ledger and fake runtime."""
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_service_worker as worker
import awtserver_agent_service_ledger as ledger
import awtserver_agent_diagnostics as diag


@unittest.skipIf(os.geteuid() == 0, "Private ledger requires ordinary user")
class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name).resolve()
        self.runtime = Mock(mode="direct")
        self.runtime.ready.return_value = True
        self.runtime.investigate.side_effect = self.advice
        self.unit = "example.service"
        self.reader = patch.object(ledger.services, "observe", side_effect=self.report)
        self.observe = self.reader.start()
        self.addCleanup(self.reader.stop)
        self.state = "failed"

    def report(self, unit, maintenance, dependency):
        import time
        failed = self.state == "failed"
        return {"unit": unit, "dependency_unit": dependency, "maintenance": maintenance,
                "unit_state": self.state, "unit_result": "exit-code" if failed else "success",
                "application_health_verified": False, "execution_authorized": False,
                "inference_eligible": failed and maintenance == "no",
                "diagnostic_evidence": dict(health="failed", dependency="unknown", maintenance=maintenance,
                    restart="unknown", recent_change="unknown", service_error="unknown",
                    unit_result="exit-code", dependency_unit_state="not_configured",
                    observed_at_epoch=int(time.time())) if failed else None}

    def advice(self, evidence):
        return {"status": "completed", "result": dict(
            observations=evidence, decision="escalate", execution_authorized=False,
            diagnostic_execution_authorized=False, model_mode="direct",
            model_status="advisory_only", advice=diag.baseline_advice(evidence))}

    def run_worker(self, unit=None, maintenance="no"):
        return worker.run_once(self.directory, unit or self.unit, maintenance, runtime=self.runtime)

    def test_active_and_maintenance_skip_runtime(self):
        self.state = "active"
        self.assertEqual(self.run_worker()["status"], "no_failed_unit_episode")
        self.state = "failed"
        self.assertEqual(self.run_worker(maintenance="unknown")["status"], "review_without_inference")
        self.runtime.ready.assert_not_called()
        self.runtime.investigate.assert_not_called()

    def test_observation_only(self):
        value = worker.run_once(self.directory, self.unit, "no")
        self.assertEqual(value["status"], "eligible_unreserved")
        self.assertIsNone(value["reservation"])

    def test_unavailable_runtime_does_not_spend_claim(self):
        self.runtime.ready.return_value = False
        self.assertEqual(self.run_worker()["status"], "runtime_not_ready")
        self.runtime.investigate.assert_not_called()
        self.runtime.ready.return_value = True
        self.assertEqual(self.run_worker()["completion"]["outcome"]["status"], "advisory_only")

    def test_single_inference_and_fresh_postcheck(self):
        value = self.run_worker()
        self.assertEqual(value["completion"]["outcome"]["status"], "advisory_only")
        self.assertEqual(self.observe.call_count, 3)
        self.assertFalse(value["execution_authorized"])
        self.assertEqual(self.run_worker()["status"], "already_investigated")
        self.runtime.investigate.assert_called_once()

    def test_recovery_during_preflight_skips_claim(self):
        def ready():
            self.state = "active"
            return True
        self.runtime.ready.side_effect = ready
        self.assertEqual(self.run_worker()["status"], "unit_active_observed_not_recovery_verified")
        self.runtime.investigate.assert_not_called()

    def test_recovery_during_inference_suppresses_advice(self):
        def recover(evidence):
            self.state = "active"
            return self.advice(evidence)
        self.runtime.investigate.side_effect = recover
        value = self.run_worker()
        self.assertEqual(value["completion"]["outcome"], {"status": "superseded_by_observation"})
        self.assertFalse(value["completion"]["incident_closure_authorized"])

    def test_uncertain_inference_preserves_claim_across_targets(self):
        self.runtime.investigate.side_effect = None
        self.runtime.investigate.return_value = {"status": "uncertain"}
        self.assertEqual(self.run_worker()["status"], "inference_pending_reconciliation")
        self.assertEqual(self.run_worker()["status"], "already_reserved")
        self.assertEqual(self.run_worker("other.service")["status"], "another_inference_reserved")
        self.runtime.investigate.assert_called_once()

    def test_confirmed_not_started_and_invalid_result_are_terminal(self):
        self.runtime.investigate.side_effect = None
        self.runtime.investigate.return_value = {"status": "not_started"}
        self.assertEqual(self.run_worker()["completion"]["outcome"]["status"], "interrupted")
        self.assertEqual(self.run_worker()["status"], "already_investigated")
        self.runtime.investigate.return_value = {"status": "completed", "result": {"model_mode": "thinking"}}
        self.assertEqual(self.run_worker("other.service")["completion"]["outcome"]["status"], "interrupted")

    def test_worker_lock_prevents_overlap(self):
        with worker.worker_lock(self.directory) as locked:
            self.assertTrue(locked)
            self.assertEqual(self.run_worker()["status"], "worker_busy")
        self.observe.assert_not_called()
        self.runtime.ready.assert_not_called()

    def test_unsafe_lock_refused(self):
        (self.directory / worker.LOCK_NAME).symlink_to(self.directory / "foreign")
        with self.assertRaises(OSError):
            self.run_worker()
        self.observe.assert_not_called()


class RuntimeTests(unittest.TestCase):
    def test_timeout_never_claims_termination(self):
        with patch.object(worker.subprocess, "run", side_effect=subprocess.TimeoutExpired("child", 150)) as run:
            value = worker.IsolatedRuntime("direct").investigate({})
        self.assertEqual(value, {"status": "uncertain"})
        self.assertEqual(run.call_args.kwargs["timeout"], 150)

    def test_child_response_limit(self):
        with patch.object(worker.subprocess, "run", return_value=Mock(stdout=b"x" * (ledger.MAX_RESULT + 1))):
            self.assertFalse(worker.IsolatedRuntime("thinking").ready())

    def test_probe_low_memory_refuses_before_api(self):
        with patch.object(worker.os, "geteuid", return_value=1000), \
             patch.object(worker.socket, "if_nameindex", return_value=[(1, "lo")]), \
             patch.object(worker, "available_ram", return_value=False), \
             patch.object(diag, "api") as api:
            self.assertFalse(worker.preflight())
        api.assert_not_called()

    def test_preflight_failure_child_does_not_infer(self):
        with patch.object(worker, "preflight", return_value=False), patch.object(diag, "assess") as assess:
            self.assertEqual(worker.child("direct"), {"status": "not_started"})
        assess.assert_not_called()


if __name__ == "__main__":
    unittest.main()
