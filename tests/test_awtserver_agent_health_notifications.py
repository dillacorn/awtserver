"""Health notification producers use existing bounded local observations."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notifications as queue
import awtserver_agent_notification_mail_vm as mail


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class HealthNotificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 10000
        clock = patch.object(queue.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def root(self, state, pressure=(), **changes):
        report = dict(source="current_namespace_root", observed_at_epoch=self.now,
                      observation_state="source_unavailable" if state == "unavailable" else "capacity_observed",
                      pressure_state=state, pressure=list(pressure),
                      preview_threshold_percent=85, preview_recovery_percent=80,
                      identity_scope="current_mount_namespace", enrolled_policy=False,
                      execution_authorized=False, incident_closure_authorized=False)
        with patch.object(queue.readonly.storage, "observe_current_root", return_value=report | changes):
            result = queue.poll_root(self.directory)
        self.now += 1
        self.assertFalse(result["execution_authorized"])
        return result

    def unit(self, name, state="active", result="success"):
        return dict(unit=name, state=state, result=result,
                    observation_state="source_unavailable" if state == "unknown" else "unit_state_observed")

    def systemd(self, *rows, **changes):
        report = dict(source="selected_systemd_units", observed_at_epoch=self.now,
                      observation_state="review_required" if rows else "source_unavailable",
                      application_health_verified=False, execution_authorized=False,
                      incident_closure_authorized=False)
        if rows:
            report["units"] = list(rows)
        with patch.object(queue.readonly.systemd_status, "observe_status", return_value=report | changes):
            result = queue.poll_systemd(self.directory)
        self.now += 1
        return result

    def events(self):
        return queue.list_pending(self.directory)["events"]

    def test_root_pressure_hysteresis_and_unknown(self):
        self.assertEqual(self.root("below_recovery_threshold")["pending_count"], 0)
        self.root("pressure", ("capacity",))
        self.assertEqual(self.root("between_thresholds")["queued_event_ids"], [])
        self.root("unavailable")
        self.assertEqual(self.root("pressure", ("capacity",))["queued_event_ids"], [])
        self.root("pressure", ("capacity", "inodes", "read_only"))
        self.root("below_recovery_threshold")
        self.root("pressure", ("capacity",))
        self.assertEqual([e["kind"] for e in self.events()],
                         ["root_capacity", "root_unavailable", "root_inodes",
                          "root_read_only", "root_capacity"])

    def test_sandbox_read_only_root_not_reported_as_host_fault(self):
        report = dict(source="current_namespace_root", observed_at_epoch=self.now,
                      observation_state="capacity_observed", pressure_state="pressure",
                      pressure=["read_only"], bytes={"used_percent": 73},
                      inodes={"used_percent": 10}, identity_scope="current_mount_namespace",
                      enrolled_policy=False, preview_threshold_percent=85,
                      preview_recovery_percent=80, execution_authorized=False,
                      incident_closure_authorized=False)
        with patch.object(queue.readonly.storage, "observe_current_root", return_value=report):
            self.assertEqual(queue.poll_root(self.directory, capacity_only=True)["pending_count"], 0)
        report["pressure"] = ["capacity", "read_only"]
        report["bytes"]["used_percent"] = 90
        with patch.object(queue.readonly.storage, "observe_current_root", return_value=report):
            queue.poll_root(self.directory, capacity_only=True)
        self.assertEqual([e["kind"] for e in self.events()], ["root_capacity"])

    def test_systemd_exact_targets_and_recurrence(self):
        a, b = self.unit("a.service", "failed", "exit-code"), self.unit("b.service", "failed", "oom-kill")
        self.systemd(a, b)
        self.systemd(a, b)
        self.systemd(self.unit("a.service", "inactive"), b)
        self.systemd(a, b)
        self.assertEqual(len(self.events()), 2)
        self.systemd(self.unit("a.service"), b)
        self.systemd(a, b)
        self.assertEqual([e["target"] for e in self.events()], ["a.service", "b.service", "a.service"])

    def test_source_unavailable_does_not_reset_units(self):
        a = self.unit("a.service", "failed", "exit-code")
        self.systemd(a)
        self.systemd()
        self.systemd()
        self.systemd(self.unit("a.service", "unknown", "unknown"))
        self.systemd(a)
        self.assertEqual([e["kind"] for e in self.events()],
                         ["unit_failed", "systemd_unavailable", "unit_unavailable"])

    def test_sources_independent_and_fixed_mail(self):
        self.root("pressure", ("capacity",))
        self.systemd(self.unit("a.service", "failed", "exit-code"))
        events = self.events()
        self.assertEqual(len(events), 2)
        self.assertIn("current namespace root only", mail.message(events[0], "operator@example.invalid"))
        message = mail.message(events[1], "operator@example.invalid")
        self.assertIn("Target: a.service.", message)
        self.assertNotIn("SnapRAID", message)
        self.assertNotIn("backup success", message)

    def test_refuse_invalid_or_stale_evidence_atomically(self):
        for changes in (dict(execution_authorized=True), dict(observed_at_epoch=self.now-31)):
            with self.assertRaises(ValueError):
                self.root("pressure", ("capacity",), **changes)
        a = self.unit("a.service", "failed", "exit-code")
        with self.assertRaises(ValueError):
            self.systemd(a, a)
        self.assertEqual(self.systemd(a)["pending_count"], 1)

    def test_full_queue_rolls_back_all_targets(self):
        self.root("pressure", ("capacity",))
        a, b = self.unit("a.service", "failed", "exit-code"), self.unit("b.service", "failed", "exit-code")
        with patch.object(queue, "MAX_EVENTS", 2), self.assertRaises(ValueError):
            self.systemd(a, b)
        self.assertEqual(self.systemd(a, b)["pending_count"], 3)

    def test_v2_upgrade_preserves_submission(self):
        path = self.directory / queue.DB_NAME
        with closing(sqlite3.connect(path)) as db:
            for sql in queue.V2_SCHEMA:
                db.execute(sql)
            db.execute(f"PRAGMA application_id={queue.APP_ID}")
            db.execute("PRAGMA user_version=2")
            db.execute("INSERT INTO outbox VALUES (?,?,?,?,?)",
                       ("a"*32, self.now, "overdue_completion", self.now-600, self.now-300))
            db.execute("INSERT INTO delivery VALUES (?,?,'submitted',?)",
                       ("a"*32, self.now, self.now))
            db.commit()
        path.chmod(0o600)
        self.root("pressure", ("capacity",))
        listing = queue.list_pending(self.directory)
        self.assertEqual(listing["pending_count"], 1)
        self.assertEqual(listing["submission_counts"], {"submitted": 1})
        self.assertEqual(listing["events"][0]["kind"], "root_capacity")

    def resources(self, cpu=95, available=5, free=10, *, advance=60, missing=False):
        report = dict(source="local_procfs", observed_at_epoch=self.now,
                      observation_state="source_unavailable" if missing else "resources_observed",
                      cpu_busy_percent=cpu, memory_total_bytes=100, memory_available_bytes=available,
                      swap_total_bytes=100, swap_free_bytes=free,
                      execution_authorized=False, incident_closure_authorized=False)
        with patch.object(queue.readonly, "observe_system_resources", return_value=report):
            result = queue.poll_resources(self.directory)
        self.now += advance
        return result

    def test_resource_confirmation_dedup_and_recurrence(self):
        self.assertEqual(self.resources()["pending_count"], 0)
        self.assertEqual(self.resources()["pending_count"], 0)
        self.assertEqual(self.resources()["pending_count"], 3)
        self.assertEqual(self.resources()["queued_event_ids"], [])
        self.resources(cpu=None, missing=True)
        self.resources()
        self.resources()
        self.resources()
        self.assertEqual([e["kind"] for e in self.events()],
                         ["resource_cpu", "resource_ram", "resource_swap", "resource_unavailable"])
        self.resources(cpu=60, available=30, free=50)
        self.resources()
        self.resources()
        self.assertEqual(len(self.resources()["queued_event_ids"]), 3)
        self.assertEqual(len(queue.export_history(self.directory)["entries"]), 7)

    def test_resource_gap_and_short_reads_do_not_confirm(self):
        self.resources(advance=1)
        self.resources(advance=59)
        self.resources(advance=200)
        self.assertEqual(self.resources()["pending_count"], 0)
        self.resources(cpu=60, available=50, free=50)
        self.resources()
        self.resources()
        self.assertEqual(self.resources()["pending_count"], 3)

    def test_clock_regression_refused(self):
        self.root("pressure", ("capacity",))
        self.now -= 20
        with self.assertRaises(ValueError):
            self.root("below_recovery_threshold")
        self.assertEqual(len(self.events()), 1)


if __name__ == "__main__":
    unittest.main()

