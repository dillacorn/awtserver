import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_status_producer as producer
import awtserver_agent_native_status as native

CLEAN = b"SnapRAID status report:\nNo sync is in progress.\nNo error detected.\n"
POLICY = {"schema_version": 1, "config_target": "/etc/snapraid.conf",
          "binary_sha256": "a" * 64, "config_sha256": "b" * 64}


class ProducerTests(unittest.TestCase):
    def test_enrollment_strict(self):
        self.assertEqual(producer.validate_policy(POLICY), POLICY)
        self.assertEqual(producer.validate_policy({**POLICY, "config_target":
                          "/etc/snapraid/omv-snapraid-example.conf"})["config_target"],
                         "/etc/snapraid/omv-snapraid-example.conf")
        for changes in ({"schema_version": True}, {"binary_sha256": "bad"},
                        {"config_target": "/etc/snapraid/../shadow"},
                        {"config_target": "/tmp/config"}, {"command": "sync"}):
            with self.assertRaises(ValueError):
                producer.validate_policy({**POLICY, **changes})

    def test_guard_before_any_io(self):
        with patch.object(producer, "apply_guard", side_effect=ValueError("blocked")), \
                patch.object(producer, "trusted_directory") as directory:
            with self.assertRaises(ValueError):
                producer.collect(True)
            directory.assert_not_called()

    def test_native_command_and_merged_output(self):
        with tempfile.TemporaryFile() as stream, \
                patch.object(producer.subprocess, "Popen") as popen:
            process = popen.return_value
            process.returncode = 0
            process.wait.side_effect = lambda **kwargs: stream.write(CLEAN)
            result = producer.capture_status(stream)
        self.assertEqual(result["status_output"], CLEAN.decode())
        self.assertTrue(result["capture_complete"])
        self.assertEqual(popen.call_args.args[0],
                         ["/usr/bin/snapraid", "-c", "/etc/snapraid.conf", "status"])
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.STDOUT)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_timeout_kills_process_group(self):
        with tempfile.TemporaryFile() as stream, \
                patch.object(producer.subprocess, "Popen") as popen, \
                patch.object(producer.os, "killpg") as kill:
            process = popen.return_value
            process.pid = 1234
            process.returncode = -9
            process.wait.side_effect = [subprocess.TimeoutExpired("status", 120), -9]
            result = producer.capture_status(stream)
        self.assertFalse(result["capture_complete"])
        self.assertEqual(result["status_exit"], -9)
        kill.assert_called_once_with(1234, producer.signal.SIGKILL)

    def test_output_cap_and_invalid_utf8(self):
        for data in (b"x" * native.MAX_OUTPUT, b"\xff"):
            with tempfile.TemporaryFile() as stream, \
                    patch.object(producer.subprocess, "Popen") as popen:
                process = popen.return_value
                process.returncode = 0
                process.wait.side_effect = lambda **kwargs: stream.write(data)
                result = producer.capture_status(stream)
            self.assertFalse(result["capture_complete"])

    def test_publication_atomic_and_preserves_unrelated_file(self):
        snapshot = native.summarize_capture({
            "captured_at_epoch": 1000, "status_exit": 0,
            "capture_complete": True, "status_output": CLEAN.decode()})
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(producer, "trusted_directory"):
            destination = Path(tmp) / "snapraid.json"
            producer.publish_snapshot(snapshot, destination)
            self.assertEqual(json.loads(destination.read_text()), snapshot)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o644)
            with patch.object(native, "read_snapshot", return_value=snapshot):
                with self.assertRaises(ValueError):
                    producer.publish_snapshot({**snapshot, "captured_at_epoch": 999}, destination)
                producer.publish_snapshot({**snapshot, "captured_at_epoch": 1001}, destination)
            self.assertEqual(json.loads(destination.read_text())["captured_at_epoch"], 1001)
            destination.write_text("unrelated")
            with patch.object(native, "read_snapshot", side_effect=ValueError("invalid")):
                with self.assertRaises(ValueError):
                    producer.publish_snapshot(snapshot, destination)
            self.assertEqual(destination.read_text(), "unrelated")
            self.assertEqual(list(Path(tmp).iterdir()), [destination])


if __name__ == "__main__":
    unittest.main()
