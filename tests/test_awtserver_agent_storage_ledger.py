"""Private durable pressure transitions; no live storage changes."""
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_storage_pressure as pressure
import awtserver_agent_storage_ledger as ledger


@unittest.skipIf(os.geteuid() == 0, "Private ledger requires ordinary user")
class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.path = self.directory / ledger.DB_NAME
        self.now = 10000
        self.boot = patch.object(ledger, "context", return_value="boot1")
        self.context = self.boot.start()
        self.addCleanup(self.boot.stop)
        clock = patch.object(ledger.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def report(self, percent, *, mount=10, read_only=False):
        if percent is None:
            return ledger.unknown(self.now, "fixture_unavailable")
        stats = SimpleNamespace(f_blocks=100, f_bfree=100-percent, f_bavail=100-percent,
            f_frsize=1024, f_files=100, f_ffree=90, f_favail=90, f_flag=0)
        return {"schema":1,"target":"root","threshold_percent":85,"recovery_percent":80,
            "execution_authorized":False,"incident_closure_authorized":False,
            "device":"8:2","fstype":"ext4","mount_id":mount,
            "identity_scope":"current_mount_namespace","observed_at_epoch":self.now,
            **pressure.classify(stats,read_only)}

    def poll(self, percent, **kwargs):
        with patch.object(pressure,"observe_root",return_value=self.report(percent,**kwargs)):
            result = ledger.poll(self.directory,"8:2","ext4")
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["incident_closure_authorized"])
        self.now += 1
        return result

    def rows(self, table):
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("SELECT * FROM " + table + " ORDER BY rowid")]

    def test_healthy_then_pressure_hysteresis_recurrence(self):
        self.assertIsNone(self.poll(70)["incident_id"])
        first = self.poll(93)
        self.assertEqual(first["event_kind"],"pressure_observed")
        self.assertIsNone(self.poll(91)["event_id"])
        band = self.poll(83)
        self.assertEqual(band["incident_id"],first["incident_id"])
        self.assertTrue(band["episode_open"])
        self.assertIsNone(band["event_id"])
        self.assertIsNone(self.poll(90)["event_id"])
        recovered = self.poll(73)
        self.assertFalse(recovered["episode_open"])
        self.assertEqual(recovered["event_kind"],"below_threshold_observed")
        self.assertEqual(recovered["status"],"below_threshold_observed_not_repair_verified")
        self.assertIsNone(self.poll(72)["event_id"])
        second = self.poll(93)
        self.assertNotEqual(first["incident_id"],second["incident_id"])
        self.assertEqual(len(self.rows("events")),3)
        self.assertEqual(len(self.rows("episodes")),2)
        self.assertEqual(json.loads(self.rows("episodes")[0]["first_report"])["bytes"]["used_percent"],93)

    def test_unavailable_never_ends_episode(self):
        first = self.poll(93)
        unknown = self.poll(None)
        self.assertEqual(unknown["event_kind"],"observation_unavailable")
        self.assertEqual(unknown["incident_id"],first["incident_id"])
        self.assertTrue(unknown["episode_open"])
        self.assertIsNone(self.poll(None)["event_id"])
        self.assertTrue(self.poll(83)["episode_open"])
        self.assertEqual(self.poll(73)["event_kind"],"below_threshold_observed")

    def test_initial_unavailable_requires_review(self):
        self.assertEqual(self.poll(None)["review_hold"],"initial_identity_unavailable")
        self.assertTrue(self.poll(73)["episode_open"])
        self.assertIsNone(self.rows("episodes")[0]["below_seen"])

    def test_read_only_sticky_review(self):
        first = self.poll(93,read_only=True)
        self.assertEqual(first["review_hold"],"read_only_observed")
        self.assertTrue(self.poll(73)["episode_open"])
        self.assertIsNone(self.poll(73)["event_id"])

    def test_mount_change_preserves_original(self):
        self.poll(93)
        changed = self.poll(73,mount=11)
        self.assertEqual(changed["review_hold"],"identity_changed")
        self.assertEqual(changed["observation"]["state"],"unavailable")
        self.assertEqual(self.rows("scope")[0]["mount_id"],10)
        self.assertTrue(self.poll(73)["episode_open"])

    def test_boot_change_refuses_sampling(self):
        self.poll(93)
        self.context.return_value = "boot2"
        with patch.object(pressure,"observe_root") as probe:
            changed = ledger.poll(self.directory,"8:2","ext4")
            probe.assert_not_called()
        self.assertEqual(changed["review_hold"],"identity_changed")
        self.assertEqual(self.rows("scope")[0]["context"],"boot1")
        self.assertTrue(changed["episode_open"])

    def test_selection_change_and_clock_regression(self):
        self.poll(93)
        before = self.rows("episodes")
        with self.assertRaises(ValueError):
            ledger.poll(self.directory,"8:2","ext4",90,80)
        self.now -= 10
        with patch.object(pressure,"observe_root",return_value=self.report(73)), self.assertRaises(ValueError):
            ledger.poll(self.directory,"8:2","ext4")
        self.assertEqual(before,self.rows("episodes"))

    def test_stale_observation_not_recovery(self):
        self.poll(93)
        stale = self.report(73) | {"observed_at_epoch":self.now-31}
        with patch.object(pressure,"observe_root",return_value=stale):
            result = ledger.poll(self.directory,"8:2","ext4")
        self.assertTrue(result["episode_open"])
        self.assertEqual(result["observation"]["reason"],"stale_observation")

    def test_transaction_failure_rolls_back(self):
        self.poll(93)
        before = self.rows("episodes")
        # Simulate a failure after the episode update, before the event commit.
        with patch.object(ledger.uuid,"uuid4",side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.poll(73)
        self.assertEqual(before,self.rows("episodes"))
        self.assertEqual(len(self.rows("events")),1)

    def test_lock_busy_and_foreign_db(self):
        fd = os.open(self.directory,os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.poll(93)
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE foreign_data(x)")
            db.commit()
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            self.poll(93)
        self.assertEqual(self.rows("foreign_data"),[])

    def test_symlink_refusal(self):
        target = self.directory / "foreign"
        target.write_bytes(b"preserve")
        self.path.symlink_to(target)
        with self.assertRaises(ValueError):
            self.poll(93)
        self.assertEqual(target.read_bytes(),b"preserve")

    def test_database_limit_refusal(self):
        self.poll(93)
        before = self.rows("episodes")
        with patch.object(ledger,"MAX_DB_BYTES",4096), self.assertRaises(ValueError):
            self.poll(73)
        self.assertEqual(before,self.rows("episodes"))


class ScopeTests(unittest.TestCase):
    def test_actual_kernel_context(self):
        boot, namespace = json.loads(ledger.context())
        self.assertEqual(len(boot),36)
        self.assertTrue(namespace.startswith("mnt:["))


if __name__ == "__main__":
    unittest.main()
