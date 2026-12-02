"""Scheduled-cycle candidate: real durable ledger, synthetic observations/runtime."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_service_cycle as cycle
import awtserver_agent_service_ledger as ledger
import awtserver_agent_diagnostics as diag


class PolicyTests(unittest.TestCase):
    def test_exact_policy(self):
        row = {"unit": "app.service", "maintenance": "no", "dependency": None}
        good = {"schema_version": 1, "mode": "off", "units": [row]}
        self.assertEqual(cycle.validate_policy(good), ("off", (("app.service", "no", None),)))
        for bad in (good | {"mode": "thinking"}, good | {"socket": "/tmp/secret"},
                    good | {"units": [row, row]}, good | {"units": [row | {"dependency": "app.service"}]},
                    good | {"units": [row | {"unit": "../private"}]},
                    good | {"units": [row | {"maintenance": "maybe"}]},
                    good | {"units": [row | {"command": "private sentinel"}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cycle.validate_policy(bad)


@unittest.skipIf(os.geteuid() == 0, "Private ledger requires ordinary user")
class CycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.policy = ("direct", (("a.service", "no", None), ("b.service", "no", None)))
        self.runtime = Mock(mode="direct")
        self.runtime.ready.return_value = True
        self.runtime.investigate.side_effect = self.advice
        self.states = {}
        for obj, name, kwargs in (
                (cycle, "STATE", {"new": self.directory}),
                (cycle, "read_policy", {"side_effect": lambda: self.policy}),
                (ledger.services, "observe", {"side_effect": self.observe}),
                (cycle.broker, "BrokerRuntime", {"return_value": self.runtime})):
            mock = patch.object(obj, name, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def observe(self, unit, maintenance, dependency):
        state = self.states.get(unit, "failed")
        failed = state == "failed"
        return dict(unit=unit, dependency_unit=dependency, maintenance=maintenance,
                    unit_state=state, unit_result="exit-code" if failed else "success",
                    application_health_verified=False, execution_authorized=False,
                    inference_eligible=failed and maintenance == "no",
                    diagnostic_evidence=dict(health="failed", dependency="unknown", maintenance=maintenance,
                        restart="unknown", recent_change="unknown", service_error="unknown",
                        unit_result="exit-code", dependency_unit_state="not_configured",
                        observed_at_epoch=int(time.time())) if failed else None)

    def advice(self, evidence):
        return {"status": "completed", "result": dict(observations=evidence, decision="escalate",
                execution_authorized=False, diagnostic_execution_authorized=False, model_mode="direct",
                model_status="advisory_only", advice=diag.baseline_advice(evidence))}

    def test_all_units_before_single_inference_and_next_episode(self):
        def check(evidence):
            with ledger.transaction(self.directory) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM episodes").fetchone()[0], 2)
            return self.advice(evidence)
        self.runtime.investigate.side_effect = check
        first = cycle.run_cycle()
        self.assertEqual(first["investigation"]["unit"], "a.service")
        self.runtime.investigate.assert_called_once()
        self.assertNotIn("advice", repr(first))
        self.assertFalse(first["execution_authorized"])
        self.assertEqual(cycle.run_cycle()["investigation"]["unit"], "b.service")
        self.assertIsNone(cycle.run_cycle()["investigation"])
        self.assertEqual(self.runtime.investigate.call_count, 2)

    def test_off_healthy_and_maintenance_never_probe(self):
        self.policy = ("off", self.policy[1])
        self.assertIsNone(cycle.run_cycle()["investigation"])
        self.states["a.service"] = "active"
        self.policy = ("direct", (("a.service", "no", None), ("b.service", "yes", None)))
        self.assertIsNone(cycle.run_cycle()["investigation"])
        self.runtime.ready.assert_not_called()

    def test_pending_removed_target_blocks_new_runtime_but_polls_continue(self):
        self.runtime.investigate.side_effect = None
        self.runtime.investigate.return_value = {"status": "uncertain"}
        first = cycle.run_cycle()
        self.assertEqual(first["investigation"]["status"], "inference_pending_reconciliation")
        self.policy = ("direct", (("b.service", "no", None),))
        second = cycle.run_cycle()
        self.assertEqual(second["status"], "pending_reconciliation")
        self.assertEqual(second["units"][0]["unit"], "b.service")
        self.runtime.ready.assert_called_once()

    def test_policy_change_during_readiness_does_not_reserve(self):
        def change():
            self.policy = ("off", self.policy[1])
            return True
        self.runtime.ready.side_effect = change
        self.assertEqual(cycle.run_cycle()["status"], "policy_changed")
        self.runtime.investigate.assert_not_called()
        self.assertFalse(ledger.pending_reservation(self.directory))

    def test_policy_change_during_completed_inference_discards_advice(self):
        def change(evidence):
            self.policy = ("off", self.policy[1])
            return self.advice(evidence)
        self.runtime.investigate.side_effect = change
        self.assertEqual(cycle.run_cycle()["status"], "policy_changed")
        with ledger.transaction(self.directory) as db:
            outcome = db.execute("SELECT outcome FROM episodes WHERE unit='a.service'").fetchone()[0]
        self.assertEqual(diag.parse(outcome), {"status": "interrupted"})

    def test_policy_change_during_uncertain_inference_preserves_claim(self):
        def change(evidence):
            self.policy = ("off", self.policy[1])
            return {"status": "uncertain"}
        self.runtime.investigate.side_effect = change
        self.assertEqual(cycle.run_cycle()["status"], "policy_changed")
        self.assertTrue(ledger.pending_reservation(self.directory))

    def test_cycle_lock(self):
        with cycle.worker.worker_lock(self.directory, lock_name=cycle.CYCLE_LOCK):
            self.assertEqual(cycle.run_cycle()["status"], "cycle_busy")
        self.runtime.ready.assert_not_called()


if __name__ == "__main__":
    unittest.main()
