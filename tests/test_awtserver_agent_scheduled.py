"""Scheduled read-only producers, no host service or filesystem changes."""
import contextlib
import io
import json
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_scheduled as scheduled


class ScheduledTests(unittest.TestCase):
    def test_real_isolated_entrypoint_imports_local_modules(self):
        # The actual service uses -I -B and an absolute program path.
        # Only a temporary ledger can be written.
        script = Path(scheduled.__file__).with_name("awtserver_agent_incidents.py")
        with tempfile.TemporaryDirectory() as td:
            result = subprocess.run([sys.executable, "-I", "-B", str(script),
                "poll-aio", "--state-dir", td], cwd="/", capture_output=True,
                timeout=30, check=False)
            self.assertIn(result.returncode, (0, 1))
            self.assertNotIn(b"Traceback", result.stderr)
            self.assertNotIn(b"ModuleNotFoundError", result.stderr)
            lines = result.stdout.splitlines()
            self.assertTrue(lines, result.stderr.decode(errors="replace"))
            value = json.loads(lines[0])
            self.assertEqual(value["monitor_mode"], "observation_only")
            self.assertIs(value["execution_authorized"], False)

    def test_missing_policy_and_disabled_selection_do_not_poll(self):
        for raw in (None, {"schema_version": 1, "checks": []}):
            with patch.object(scheduled.native, "read_snapshot_data",
                              side_effect=FileNotFoundError if raw is None else None,
                              return_value=raw), \
                    patch.object(scheduled.os.path, "lexists", return_value=False), \
                    patch.object(scheduled.queue, "poll_aio") as aio, \
                    patch.object(scheduled.queue, "poll_systemd") as systemd:
                self.assertTrue(scheduled.poll_selected(Path("/unused")))
                aio.assert_not_called()
                systemd.assert_not_called()

    def test_strict_selection_and_no_root_poll(self):
        for raw in ({"schema_version": True, "checks": ["aio"]},
                    {"schema_version": 1, "checks": ["root"]},
                    {"schema_version": 1, "checks": ["aio", "aio"]},
                    {"schema_version": 1, "checks": ["systemd"], "command": "start"}):
            with patch.object(scheduled.native, "read_snapshot_data", return_value=raw), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(scheduled.poll_selected(Path("/unused")))
        with patch.object(scheduled, "read_selection", return_value=(True, ("systemd",))), \
                patch.object(scheduled.os, "geteuid", return_value=0), \
                patch.object(scheduled.queue, "poll_systemd") as poll, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(scheduled.poll_selected(Path("/unused")))
            poll.assert_not_called()

    def test_failure_does_not_prevent_independent_poll(self):
        report = {"pending_count": 1, "delivery_attempted": False,
                  "execution_authorized": False, "incident_closure_authorized": False}
        with patch.object(scheduled, "read_selection", return_value=(True, ("aio", "systemd"))), \
                patch.object(scheduled.os, "geteuid", return_value=65534), \
                patch.object(scheduled.queue, "poll_aio", side_effect=ValueError("private")), \
                patch.object(scheduled.queue, "poll_systemd", return_value=report) as systemd, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(scheduled.poll_selected(Path("/unused")))
            systemd.assert_called_once_with(Path("/unused"))
            self.assertIn('"poll_failed"', output.getvalue())
            self.assertIn('"poll_completed"', output.getvalue())
            self.assertNotIn("private", output.getvalue())

    def test_standalone_skips_legacy_and_requires_coverage(self):
        policy = {"schema_version": 2, "legacy_aio": False, "checks": ["systemd"]}
        for coverage in (True, False):
            report = {"pending_count": 0, "coverage_complete": coverage,
                      "delivery_attempted": False, "execution_authorized": False,
                      "incident_closure_authorized": False}
            with patch.object(scheduled.native, "read_snapshot_data", return_value=policy), \
                    patch.object(scheduled.os, "geteuid", return_value=65534), \
                    patch.object(scheduled.queue, "poll_aio") as aio, \
                    patch.object(scheduled.queue, "poll_systemd", return_value=report) as systemd, \
                    patch.object(scheduled.queue.incidents, "record_aio") as legacy, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertIs(scheduled.run_monitor(Path("/unused"), legacy), coverage)
                legacy.assert_not_called()
                aio.assert_not_called()
                systemd.assert_called_once_with(Path("/unused"))
                self.assertIn("poll_completed" if coverage else "poll_incomplete", output.getvalue())

    def test_invalid_standalone_cannot_disable_legacy(self):
        for raw in ({"schema_version": 2, "legacy_aio": False, "checks": []},
                    {"schema_version": 2, "legacy_aio": False, "checks": ["aio"]},
                    {"schema_version": 2, "legacy_aio": 0, "checks": ["systemd"]}):
            with patch.object(scheduled.native, "read_snapshot_data", return_value=raw), \
                    patch.object(scheduled.queue.incidents, "record_aio", return_value=True) as legacy, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(scheduled.run_monitor(Path("/unused"), legacy))
                legacy.assert_called_once_with(Path("/unused"))

    def test_policy_change_refuses_remaining_poll(self):
        with patch.object(scheduled, "read_selection", side_effect=[(True, ("aio", "systemd")), (True, ()), (True, ())]), \
                patch.object(scheduled.os, "geteuid", return_value=65534), \
                patch.object(scheduled.queue, "poll_aio") as aio, \
                patch.object(scheduled.queue, "poll_systemd") as systemd, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(scheduled.poll_selected(Path("/unused")))
            aio.assert_not_called()
            systemd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
