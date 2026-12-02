"""Historical snapshots: real private ledger projection, independent bounded reader."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_readonly as readonly
import awtserver_agent_service_ledger as ledger
import awtserver_agent_notifications as queue
import awtserver_agent_diagnostics as diag


class HistoryReader(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.episode = dict(incident_id="a"*32, unit="app.service", dependency_unit=None,
            first_seen=self.now-100, last_seen=self.now-10, active_seen=None,
            latest_state="failed", latest_result="exit-code", investigation="not_reserved",
            claim_evidence=None, advice=None, completed_at=None)
        self.alert = dict(event_id="b"*32, kind="unit_failed", target="app.service",
            observed_at=self.now-50, delivery_state="submitted")

    def snapshot(self, rows):
        return dict(schema_version=1, captured_at_epoch=self.now, entries=rows, more=False)

    def read(self, service, alerts):
        def source(path, **kwargs):
            value = service if path == readonly.HISTORY_SERVICE else alerts
            if value is None:
                raise OSError("private sentinel")
            return value
        with patch.object(readonly.native, "read_snapshot_data", side_effect=source), \
                patch.object(readonly.time, "time", return_value=self.now):
            return readonly.observe_incident_history()

    def test_possible_correlation_not_authority(self):
        report = self.read(self.snapshot([self.episode]), self.snapshot([self.alert]))
        self.assertEqual(report["correlations"], [{"event_id": "b"*32, "incident_id": "a"*32,
            "basis": "same_unit_observed_window", "identity_verified": False}])
        self.assertFalse(report["incident_closure_authorized"])
        self.assertFalse(report["delivery_verified"])
        self.assertFalse(report["live_state_verified"])

    def test_ambiguous_and_outside_window(self):
        for episodes in ([self.episode, self.episode | {"incident_id": "c"*32}],
                         [self.episode | {"first_seen": self.now-30}]):
            self.assertEqual(self.read(self.snapshot(episodes), self.snapshot([self.alert]))["correlations"], [])

    def test_refuses_private_extra_stale_and_future_fields(self):
        for bad in (self.snapshot([self.episode | {"raw": "private sentinel"}]),
                    self.snapshot([self.episode | {"unit": "/private/path"}]),
                    self.snapshot([self.episode, self.episode]),
                    self.snapshot([]) | {"captured_at_epoch": self.now-901},
                    self.snapshot([]) | {"captured_at_epoch": self.now+1}):
            report = self.read(bad, self.snapshot([self.alert]))
            self.assertEqual(report["observation_state"], "partial_history")
            self.assertEqual(report["sources"]["service"], {"state": "source_unavailable"})
            self.assertNotIn("private", repr(report))
        self.assertEqual(self.read(None, None)["observation_state"], "source_unavailable")


@unittest.skipIf(os.geteuid() == 0, "Private ledger requires ordinary user")
class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()

    def test_service_projection_and_claim_outcome(self):
        stamp = int(time.time())
        evidence = dict(health="failed", dependency="unknown", maintenance="no",
            restart="unknown", recent_change="unknown", service_error="unknown",
            unit_result="exit-code", dependency_unit_state="not_configured", observed_at_epoch=stamp)
        report = dict(unit="app.service", dependency_unit=None, unit_state="failed",
            unit_result="exit-code", execution_authorized=False, application_health_verified=False,
            inference_eligible=True, diagnostic_evidence=evidence, raw="private sentinel")
        with patch.object(ledger.services, "observe", return_value=report):
            result = ledger.poll(self.directory, "app.service", "no", reserve=True)
        claim = result["reservation"]["claim_id"]
        pending = ledger.export_history(self.directory)
        self.assertEqual(pending["entries"][0]["investigation"], "pending_reconciliation")
        ledger.complete(self.directory, claim, dict(observations=evidence, decision="escalate",
            execution_authorized=False, diagnostic_execution_authorized=False, model_mode="direct",
            model_status="advisory_only", advice=diag.baseline_advice(evidence)))
        exported = ledger.export_history(self.directory)
        self.assertEqual(exported["entries"][0]["investigation"], "advisory_only")
        self.assertNotIn(claim, repr(exported))
        self.assertNotIn("private sentinel", repr(exported))
        self.assertEqual(exported["entries"][0]["advice"]["next_check"], "service_errors")

    def test_notification_projection(self):
        stamp = int(time.time())
        with queue.transaction(self.directory, create=True) as db:
            queue.enqueue_health(db, "app.service", ["unit_failed"], 0, stamp, stamp, 3)
        value = queue.export_history(self.directory)
        self.assertEqual(value["entries"][0]["kind"], "unit_failed")
        self.assertEqual(value["entries"][0]["delivery_state"], "pending")
        self.assertNotIn("summary", value["entries"][0])

    def test_missing_does_not_create(self):
        for export in (ledger.export_history, queue.export_history):
            with self.assertRaises(OSError):
                export(self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
