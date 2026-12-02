import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_native_status as native

CLEAN = ("SnapRAID status report:\nNo sync is in progress.\n"
         "3% of the array is not scrubbed.\n"
         "You have 3887 files with a zero sub-second timestamp.\n"
         "No error detected.\n")


def capture(**changes):
    return {"captured_at_epoch": 1000, "status_exit": 0,
            "capture_complete": True, "status_output": CLEAN, **changes}


class NativeStatusTests(unittest.TestCase):
    def test_clean_report_is_not_live_health(self):
        snapshot = native.summarize_capture(capture())
        self.assertEqual(snapshot["unscrubbed_percent"], 3)
        self.assertEqual(snapshot["zero_subsecond_files"], 3887)
        with patch.object(native, "read_snapshot", return_value=snapshot), \
                patch.object(native.time, "time", return_value=1010):
            result = native.observe_status()
        self.assertEqual(result["observation_state"], "status_reported_only")
        for key in ("native_exit_verified", "mount_identity_verified", "live_state_verified",
                    "execution_authorized", "incident_closure_authorized"):
            self.assertIs(result[key], False)

    def test_incomplete_and_error_dominate_clean_markers(self):
        for raw in ("WARNING! The array is NOT fully synced.\n",
                    "You have a sync in progress at 99%.\n", "2 file errors\n",
                    "ERROR! private path\n"):
            with self.subTest(raw=raw):
                snapshot = native.summarize_capture(capture(status_output=CLEAN + raw))
                result = native.project_snapshot(snapshot, now=1001)
                self.assertEqual(result["observation_state"], "review_required")
                self.assertNotIn("private path", str(result))

    def test_failed_truncated_missing_and_stale(self):
        for changes, state in (({"status_exit": 1}, "review_required"),
                               ({"capture_complete": False}, "inconclusive"),
                               ({"status_output": CLEAN.rstrip()}, "inconclusive"),
                               ({"status_output": "No error detected.\n"}, "inconclusive"),
                               ({"status_output": "SnapRAID status report:\n"}, "inconclusive")):
            with self.subTest(changes=changes):
                snapshot = native.summarize_capture(capture(**changes))
                self.assertEqual(native.project_snapshot(snapshot, now=1001)["observation_state"], state)
        snapshot = native.summarize_capture(capture())
        self.assertEqual(native.project_snapshot(snapshot, now=1901)["observation_state"], "stale")
        with self.assertRaises(ValueError):
            native.project_snapshot(snapshot, now=999)

    def test_invalid_input_and_counts(self):
        for changes in ({"status_exit": True}, {"capture_complete": 1},
                        {"captured_at_epoch": -1}, {"status_output": "x" * (native.MAX_OUTPUT + 1)},
                        {"unexpected": "secret"}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    native.summarize_capture(capture(**changes))
        snapshot = native.summarize_capture(capture(status_output=CLEAN + "4% of the array is not scrubbed.\n"))
        self.assertIsNone(snapshot["unscrubbed_percent"])
        for changes in ({"sync_state": "private path"}, {"schema_version": True},
                        {"raw_output": "secret"}, {"unscrubbed_percent": 101}):
            with self.assertRaises(ValueError):
                native.validate_snapshot({**snapshot, **changes})

    def test_missing_source_and_refusal(self):
        with patch.object(native, "read_snapshot", side_effect=OSError("private path")):
            result = native.observe_status()
        self.assertEqual(result["observation_state"], "source_unavailable")
        self.assertNotIn("private path", str(result))
        with self.assertRaises(ValueError):
            native.read_snapshot(Path("relative"))
        with self.assertRaises((ValueError, OSError)):
            native.read_snapshot(Path("/proc/self/status"))

    def test_root_owned_reader_refuses_writable_parent(self):
        # /tmp is world writable even when running as root. No host writes.
        with self.assertRaises(ValueError):
            native.read_snapshot(Path("/tmp"), expected_uid=os.geteuid())


if __name__ == "__main__":
    unittest.main()
