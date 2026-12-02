"""Synthetic observations; no host commands, networking or live SnapRAID."""
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_incidents as incidents


def capture(**changes):
    return {
        "target": "test-array", "run_id": "test-01", "finished_at": 1000,
        "status_at": 1002, "sync_exit": 0, "status_exit": 0,
        "sync_output": "100% completed\nEverything OK\n",
        "status_output": "No sync is in progress.\nNo error detected.\n",
        "capture_complete": True, "mounts_verified": True, **changes,
    }


class ClassifierTests(unittest.TestCase):
    def test_success_is_capture_only(self):
        result = incidents.classify_run(capture())
        self.assertEqual(result["state"], "sync_verified_at_capture")
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["live_state_verified"])

    def test_nothing_to_do_requires_status(self):
        self.assertEqual(incidents.classify_run(capture(
            sync_output="Nothing to do\n"))["state"], "sync_verified_at_capture")
        self.assertEqual(incidents.classify_run(capture(
            sync_output="Nothing to do\n", status_output=""))["state"], "review_required")

    def test_november_failure_class_clean_status_not_enough(self):
        result = incidents.classify_run(capture(sync_exit=1,
            sync_output="99% completed\nWARNING! Unexpected data modification of a file without parity!\n2 file errors\n0 I/O errors\n0 data errors\n"))
        self.assertIn("unexpected_file_change", result["findings"])
        self.assertIn("sync_failed", result["findings"])
        self.assertIn("reported_errors", result["findings"])
        self.assertEqual(result["state"], "review_required")

    def test_contradictory_success_fails_closed(self):
        for changes in (
            {"sync_exit": 1}, {"status_exit": 1},
            {"sync_output": "Everything OK\n2 data errors\n"},
            {"sync_output": "Everything OK\nWARNING! unreviewed warning\n"},
            {"status_output": "No error detected.\n"},
            {"mounts_verified": False}, {"mounts_verified": None},
            {"capture_complete": False}, {"status_at": 999}, {"status_at": 1301},
            {"sync_output": "file name Everything OK"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(incidents.classify_run(capture(**changes))["state"],
                                 "review_required")

    def test_raw_evidence_not_exposed(self):
        value = capture(sync_output="ERROR! secret-token-example /private/path")
        self.assertNotIn("secret-token-example", json.dumps(incidents.classify_run(value)))

    def test_schema_rejects_invalid_or_injected_input(self):
        for value in (capture(sync_exit=True), capture(target="bad;command"),
                      capture(mounts_verified=1), capture(extra="command"),
                      capture(sync_output="x" * (incidents.MAX_OUTPUT + 1))):
            with self.subTest():
                self.assertRaises(ValueError, incidents.classify_run, value)
        self.assertRaises(ValueError, incidents.read_run, io.BytesIO(b'{"target":"a","target":"b"}'))
        self.assertRaises(ValueError, incidents.read_run,
                          io.BytesIO(b"x" * (incidents.MAX_INPUT + 1)))

    def test_schedule_window(self):
        for now, success, active, expected in (
            (99, None, False, "not_due"),
            (100, None, False, "awaiting_completion"),
            (120, 110, False, "verified_success_in_window"),
            (120, 99, False, "overdue_no_verified_success"),
            (120, None, True, "overdue_running"),
            (120, None, None, "overdue_activity_unknown"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(incidents.schedule_state(now=now, due=100, deadline=120,
                    last_verified_success=success, active=active), expected)

    def test_schedule_rejects_bad_evidence(self):
        self.assertRaises(ValueError, incidents.schedule_state, now=100, due=90,
                          deadline=110, last_verified_success=101, active=False)


class AioLogTests(unittest.TestCase):
    # Sanitized reproduction of the observed AIO v3.4 event sequence:
    # no real hostnames, storage identifiers, paths or private data.
    COMPLETED = ("[2026-01-01 03:54:15] snapraid-aio-script.sh: INFO: "
                 "'[COMPLETED] DIFF + SYNC + SCRUB Jobs (SnapRAID on example)'\n")
    FINISHED = ("[2026-01-02 03:45:59] snapraid-aio-script.sh: INFO: "
                "'SnapRAID SYNC Job finished'\n")
    FAILED = ("[2026-01-02 03:45:59] snapraid-aio-script.sh: WARN: "
              "'Check output of SYNC job. Could not detect marker. Not running SCRUB job.'\n"
              "[2026-01-02 03:45:59] snapraid-aio-script.sh: WARN: "
              "'[SEVERE WARNING] SYNC job ran but did not complete successfully "
              "(SnapRAID on example)'\n")
    BLOCKED = ("[2026-01-03 03:45:06] snapraid-aio-script.sh: WARN: "
               "'The array is NOT fully synced. Stopping the script.'\n"
               "[2026-01-03 03:45:06] snapraid-aio-script.sh: WARN: "
               "'[WARNING] - Previous SnapRAID sync did not complete correctly.'\n")

    def test_observed_failure_after_finished_and_next_day_abort(self):
        result = incidents.inspect_aio_log(
            (self.COMPLETED + self.FINISHED + self.FAILED + self.BLOCKED).encode())
        self.assertEqual(result["last_reported_completion"]["local_time"], "2026-01-01 03:54:15")
        self.assertEqual(result["latest_recognized_event"]["event"], "prior_sync_blocked")
        self.assertEqual(result["last_reported_failure"]["event"], "prior_sync_blocked")
        self.assertFalse(result["native_exit_verified"])
        self.assertFalse(result["live_state_verified"])
        self.assertFalse(result["execution_authorized"])

    def test_finished_is_not_completion(self):
        result = incidents.inspect_aio_log(self.FINISHED.encode())
        self.assertEqual(result["latest_recognized_event"]["event"], "sync_finished_unverified")
        self.assertIsNone(result["last_reported_completion"])

    def test_reported_completion_does_not_erase_prior_failure(self):
        result = incidents.inspect_aio_log((self.FAILED + self.COMPLETED.replace(
            "2026-01-01", "2026-01-04")).encode())
        self.assertEqual(result["latest_recognized_event"]["event"], "completion_reported")
        self.assertEqual(result["last_reported_failure"]["event"], "sync_failure_reported")
        self.assertFalse(result["native_exit_verified"])

    def test_warning_and_partial_line_not_suppressed_or_exposed(self):
        result = incidents.inspect_aio_log((self.COMPLETED +
            "[2026-01-02 03:45:59] snapraid-aio-script.sh: WARN: 'private path or secret'\n"
            + self.FINISHED.rstrip("\n")).encode())
        self.assertTrue(result["partial_final_line"])
        self.assertEqual(result["latest_recognized_event"]["event"],
                         "unclassified_warning_or_error")
        self.assertNotIn("private path", json.dumps(result))

    def test_invalid_or_unrecognized_lines(self):
        result = incidents.inspect_aio_log(
            b"fake log Everything OK\n[2026-99-99 03:45:59] snapraid-aio-script.sh: INFO: 'SnapRAID SYNC Job finished'\n")
        self.assertIsNone(result["latest_recognized_event"])
        self.assertTrue(result["invalid_event_timestamp"])
        self.assertRaises(ValueError, incidents.inspect_aio_log, b"x" * (incidents.MAX_INPUT + 1))


class AioStateTests(unittest.TestCase):
    def test_failure_not_hidden_by_later_progress(self):
        raw = (AioLogTests.COMPLETED + AioLogTests.FAILED + AioLogTests.FINISHED).encode()
        self.assertEqual(incidents.aio_observation_state(incidents.inspect_aio_log(raw)),
                         "review_required")

    def test_completion_is_only_reported_not_verified(self):
        result = incidents.inspect_aio_log(AioLogTests.COMPLETED.encode())
        self.assertEqual(incidents.aio_observation_state(result), "completion_reported_only")
        self.assertFalse(result["live_state_verified"])

    def test_incomplete_or_unknown_is_not_healthy(self):
        for raw in (b"", AioLogTests.FINISHED.encode(),
                    AioLogTests.COMPLETED.encode() + b"partial"):
            self.assertEqual(incidents.aio_observation_state(incidents.inspect_aio_log(raw)),
                             "inconclusive")


class AioFileTests(unittest.TestCase):
    def test_stable_bounded_read_and_no_modification(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "aio.log"
            raw = b"x" * incidents.MAX_INPUT + b"\n" + AioLogTests.BLOCKED.encode()
            path.write_bytes(raw)
            before = path.stat()
            result = incidents.observe_aio_file(path, expected_uid=os.geteuid())
            self.assertTrue(result["tail_limited"])
            self.assertLessEqual(result["bytes_examined"], incidents.MAX_INPUT)
            self.assertEqual(result["latest_recognized_event"]["event"], "prior_sync_blocked")
            self.assertFalse(result["execution_authorized"])
            self.assertFalse(result["live_state_verified"])
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)

    def test_missing_empty_and_noncanonical_sources(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "aio.log"
            with self.assertRaises(OSError):
                incidents.observe_aio_file(path, expected_uid=os.geteuid())
            path.touch()
            result = incidents.observe_aio_file(path, expected_uid=os.geteuid())
            self.assertIsNone(result["latest_recognized_event"])
            self.assertFalse(result["live_state_verified"])
            link = Path(td) / "link"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                incidents.observe_aio_file(link, expected_uid=os.geteuid())

    def test_unsafe_permissions_and_fifo_refused(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "aio.log"
            path.write_text("test")
            path.chmod(0o666)
            with self.assertRaises(ValueError):
                incidents.observe_aio_file(path, expected_uid=os.geteuid())
            path.unlink()
            os.mkfifo(path)
            with self.assertRaises(ValueError):
                incidents.observe_aio_file(path, expected_uid=os.geteuid())

    def test_append_during_read_refused(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "aio.log"
            path.write_text(AioLogTests.COMPLETED)
            original = os.pread

            def append_then_read(fd, count, offset):
                with path.open("a") as stream:
                    stream.write(AioLogTests.BLOCKED)
                return original(fd, count, offset)

            with patch.object(incidents.os, "pread", side_effect=append_then_read):
                with self.assertRaisesRegex(ValueError, "changed"):
                    incidents.observe_aio_file(path, expected_uid=os.geteuid())

    def test_root_cli_refuses_observation(self):
        with patch.object(incidents.os, "geteuid", return_value=0), \
                patch.object(incidents, "observe_aio_file") as observe, \
                patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(incidents.main(["observe-aio"]), 1)
            observe.assert_not_called()


@unittest.skipIf(os.geteuid() == 0, "Private ledger must be tested unprivileged")
class LedgerTests(unittest.TestCase):
    def test_poll_heartbeat_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            observed = incidents.inspect_aio_log(AioLogTests.BLOCKED.encode())
            observed.update(source="aio_log_file", observation_state="review_required")
            with patch.object(incidents, "observe_aio_file", return_value=observed), \
                    patch.object(incidents.time, "time", side_effect=[100, 400]):
                reports = []
                for _ in range(2):
                    with patch.object(sys, "stdout", io.StringIO()) as out:
                        self.assertEqual(incidents.main(["poll-aio", "--state-dir", td]), 0)
                        self.assertEqual(len(out.getvalue().splitlines()), 1)
                        reports.append(json.loads(out.getvalue()))
                self.assertEqual([r["observed_at_epoch"] for r in reports], [100, 400])
                self.assertTrue(reports[0]["recorded"])
                self.assertFalse(reports[1]["recorded"])
                self.assertEqual(reports[1]["observation_state"], "review_required")
                self.assertFalse(reports[1]["execution_authorized"])
                self.assertEqual(reports[1]["monitor_mode"], "observation_only")

    def test_poll_unavailable_returns_failure_with_heartbeat(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(incidents, "observe_aio_file", side_effect=PermissionError), \
                patch.object(sys, "stdout", io.StringIO()) as out:
            self.assertEqual(incidents.main(["poll-aio", "--state-dir", td]), 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["observation_state"], "source_unavailable")
            self.assertIn("observed_at_epoch", report)
            self.assertFalse(report["execution_authorized"])

    def test_invalid_native_capture_rejected_before_ledger_access(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            self.assertRaises(ValueError, incidents.record_run, directory, {})
            self.assertFalse((directory / incidents.DB_NAME).exists())

    def test_aio_history_survives_dedup_rotation_and_missing_source(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            failed = incidents.inspect_aio_log(AioLogTests.BLOCKED.encode())
            failed.update(source="aio_log_file", observation_state="review_required",
                          bytes_examined=100, source_mtime_epoch=100, source_size_bytes=100)
            completed = incidents.inspect_aio_log(AioLogTests.COMPLETED.encode())
            completed.update(source="aio_log_file", observation_state="completion_reported_only")
            with patch.object(incidents, "observe_aio_file", return_value=failed):
                first = incidents.record_aio(directory)
            self.assertTrue(first["recorded"])
            self.assertTrue(first["historical_failure_recorded"])
            with patch.object(incidents, "observe_aio_file",
                              return_value={**failed, "source_mtime_epoch": 101}):
                self.assertFalse(incidents.record_aio(directory)["recorded"])
            with patch.object(incidents, "observe_aio_file", return_value=completed):
                later = incidents.record_aio(directory)
            self.assertTrue(later["historical_failure_recorded"])
            self.assertFalse(later["incident_closure_authorized"])
            with patch.object(incidents, "observe_aio_file", side_effect=FileNotFoundError):
                unavailable = incidents.record_aio(directory)
            self.assertEqual(unavailable["observation_state"], "source_unavailable")
            self.assertTrue(unavailable["historical_failure_recorded"])
            self.assertFalse(unavailable["execution_authorized"])
            self.assertTrue(incidents.record_run(directory, capture())["recorded"])
            self.assertRaises(ValueError, incidents.record_run, directory,
                              capture(target=incidents.AIO_TARGET))
            with sqlite3.connect(directory / incidents.DB_NAME) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0], 4)

    def test_unavailable_aio_cli_returns_failure(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(incidents, "observe_aio_file", side_effect=PermissionError), \
                patch.object(sys, "stdout", io.StringIO()) as out:
            self.assertEqual(incidents.main(["record-aio", "--state-dir", td]), 1)
            self.assertEqual(json.loads(out.getvalue())["observation_state"], "source_unavailable")

    def test_persistence_dedup_conflict_and_original_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            failed = capture(sync_exit=1, sync_output="ERROR! original failure")
            first = incidents.record_run(path, failed)
            second = incidents.record_run(path, failed)
            self.assertTrue(first["recorded"])
            self.assertFalse(second["recorded"])
            self.assertEqual(first["evidence_sha256"], second["evidence_sha256"])
            self.assertRaises(ValueError, incidents.record_run, path, capture())
            self.assertTrue(incidents.record_run(path, capture(run_id="test-02"))["recorded"])
            with sqlite3.connect(path / incidents.DB_NAME) as db:
                rows = db.execute("SELECT capture FROM observations ORDER BY run_id").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(json.loads(rows[0][0]), failed)
            self.assertEqual((path / incidents.DB_NAME).stat().st_mode & 0o777, 0o600)

    def test_unsafe_directory_and_symlink_refused(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            path.chmod(0o755)
            self.assertRaises(ValueError, incidents.record_run, path, capture())
            path.chmod(0o700)
            victim = path / "unrelated"
            victim.write_text("preserve")
            (path / incidents.DB_NAME).symlink_to(victim)
            self.assertRaises(ValueError, incidents.record_run, path, capture())
            self.assertEqual(victim.read_text(), "preserve")

    def test_unrelated_database_refused(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            dbpath = path / incidents.DB_NAME
            with sqlite3.connect(dbpath) as db:
                db.execute("CREATE TABLE unrelated (value TEXT)")
            dbpath.chmod(0o600)
            self.assertRaises(ValueError, incidents.record_run, path, capture())
            with sqlite3.connect(dbpath) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(),
                                 [("unrelated",)])


if __name__ == "__main__":
    unittest.main()
