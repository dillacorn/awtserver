"""Private service ledger: deduplication, interruption and bounded results."""
import fcntl
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_service_ledger as ledger
import awtserver_agent_diagnostics as diag


@unittest.skipIf(os.geteuid() == 0, "Private ledger requires ordinary user")
class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name).resolve()
        self.unit = "example.service"

    def report(self, unit=None, state="failed", eligible=True, dependency=None):
        return {"unit": unit or self.unit, "dependency_unit": dependency, "maintenance": "no",
                "unit_state": state, "unit_result": "exit-code" if state == "failed" else "success",
                "application_health_verified": False, "execution_authorized": False,
                "inference_eligible": eligible and state == "failed",
                "diagnostic_evidence": dict(health="failed", dependency="unknown", maintenance="no",
                    restart="unknown", recent_change="unknown", service_error="unknown",
                    unit_result="exit-code", dependency_unit_state="not_configured",
                    observed_at_epoch=int(time.time())) if state == "failed" else None}

    def poll(self, unit=None, state="failed", eligible=True, reserve=True, dependency=None):
        with patch.object(ledger.services, "observe", return_value=self.report(unit,state,eligible,dependency)):
            return ledger.poll(self.directory, unit or self.unit, "no", dependency, reserve=reserve)

    def test_active_never_reserves(self):
        result = self.poll(state="active")
        self.assertIsNone(result["incident_id"])
        self.assertIsNone(result["reservation"])

    def test_duplicate_reservation_survives_reopen(self):
        first = self.poll()
        self.assertEqual(first["status"], "reserved")
        second = self.poll()
        self.assertEqual(first["incident_id"], second["incident_id"])
        self.assertEqual(second["status"], "already_reserved")
        self.assertIsNone(second["reservation"])
        with sqlite3.connect(self.directory / ledger.DB_NAME) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM episodes").fetchone()[0], 1)

    def test_global_pending_claim_and_terminal_interruption(self):
        first = self.poll()
        self.assertEqual(self.poll(unit="other.service")["status"], "another_inference_reserved")
        claim = first["reservation"]["claim_id"]
        self.assertEqual(ledger.complete(self.directory, claim, interrupted=True)["outcome"]["status"], "interrupted")
        self.assertEqual(self.poll()["status"], "already_investigated")
        self.assertEqual(self.poll(unit="other.service")["status"], "reserved")
        with self.assertRaises(ValueError):
            ledger.complete(self.directory, claim, interrupted=True)

    def test_unknown_does_not_end_episode_active_does_not_claim_recovery(self):
        first = self.poll(reserve=False)
        for state in ("unknown", "inactive", "activating"):
            self.assertEqual(self.poll(state=state)["incident_id"], first["incident_id"])
        active = self.poll(state="active")
        self.assertEqual(active["status"], "unit_active_observed_not_recovery_verified")
        self.assertFalse(active["incident_closure_authorized"])
        self.assertNotEqual(self.poll()["incident_id"], first["incident_id"])

    def test_active_during_pending_does_not_release_global_reservation(self):
        first = self.poll()
        self.poll(state="active")
        self.assertEqual(self.poll()["status"], "another_inference_reserved")
        ledger.complete(self.directory, first["reservation"]["claim_id"], interrupted=True)
        self.assertEqual(self.poll()["status"], "reserved")

    def test_review_only_then_eligible(self):
        first = self.poll(eligible=False)
        self.assertEqual(first["status"], "review_without_inference")
        self.assertEqual(self.poll()["incident_id"], first["incident_id"])

    def test_dependency_reconfiguration_refused(self):
        self.poll(reserve=False)
        with self.assertRaises(ValueError):
            self.poll(dependency="other.service")

    def test_completion_matches_exact_evidence_and_advice(self):
        reservation = self.poll()["reservation"]
        evidence = reservation["evidence"]
        result = dict(observations=evidence, decision="escalate", execution_authorized=False,
                      diagnostic_execution_authorized=False, model_mode="direct", model_status="advisory_only",
                      advice=diag.baseline_advice(evidence))
        for changed in (result | {"execution_authorized": True},
                        result | {"observations": evidence | {"restart":"attempted"}},
                        result | {"advice": result["advice"] | {"next_check":"restart"}},
                        result | {"advice": result["advice"] | {"confirmed":0}}):
            with self.assertRaises(ValueError):
                ledger.complete(self.directory, reservation["claim_id"], changed)
        final = ledger.complete(self.directory, reservation["claim_id"], result)
        self.assertEqual(final["outcome"]["status"], "advisory_only")
        self.assertEqual(self.poll()["status"], "already_investigated")
        self.assertFalse(final["execution_authorized"])

    def test_superseded_result_not_presented_as_current_advice(self):
        reservation = self.poll()["reservation"]
        evidence = reservation["evidence"]
        result = dict(observations=evidence, decision="escalate", execution_authorized=False,
                      diagnostic_execution_authorized=False, model_mode="direct", model_status="advisory_only",
                      advice=diag.baseline_advice(evidence))
        self.poll(state="active")
        final = ledger.complete(self.directory, reservation["claim_id"], result)
        self.assertEqual(final["outcome"], {"status": "superseded_by_observation"})
        self.assertFalse(final["incident_closure_authorized"])

    def test_concurrent_directory_lock_refuses_without_write(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.poll()
            self.assertFalse((self.directory / ledger.DB_NAME).exists())
        finally:
            os.close(fd)
        self.assertEqual(self.poll()["status"], "reserved")

    def test_stale_completion_requires_interrupted_reconciliation(self):
        reservation = self.poll()["reservation"]
        with patch.object(ledger.time, "time", return_value=reservation["evidence"]["observed_at_epoch"]+901):
            with self.assertRaises(ValueError):
                ledger.complete(self.directory, reservation["claim_id"], {})
        self.assertEqual(self.poll()["status"], "already_reserved")
        ledger.complete(self.directory, reservation["claim_id"], interrupted=True)

    def test_unsafe_directory_and_existing_file(self):
        self.directory.chmod(0o755)
        with self.assertRaises(ValueError):
            self.poll()
        self.directory.chmod(0o700)
        path = self.directory / ledger.DB_NAME
        path.symlink_to(self.directory / "foreign")
        with self.assertRaises(ValueError):
            self.poll()

    def test_other_database_refused(self):
        path = self.directory / ledger.DB_NAME
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE foreign_data (value TEXT)")
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            self.poll()
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchone()[0], "foreign_data")


if __name__ == "__main__":
    unittest.main()
