"""Typed Unix transport and durable uncertainty gate; no Docker or live inference."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_service_broker as bridge
import awtserver_agent_service_ledger as ledger
import awtserver_agent_diagnostics as diag


class BrokerEntrypointTests(unittest.TestCase):
    def test_isolated_script_imports_and_refuses_missing_listener(self):
        script = Path(bridge.__file__).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "PYTHONPATH": tmp}
            args = [sys.executable, "-I", "-B", str(script)]
            help_result = subprocess.run(args + ["--help"], cwd=tmp, env=env,
                capture_output=True, text=True, timeout=15)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("--vm-owner", help_result.stdout)
            refused = subprocess.run(args + ["--state-dir", tmp, "--worker-uid", "65534",
                "--mode", "direct", "--vm-owner"], cwd=tmp, env=env,
                capture_output=True, text=True, timeout=15)
            self.assertEqual(refused.returncode, 1)
            self.assertEqual(refused.stderr.strip(), "ERROR: inference broker refused")
            self.assertEqual(list(Path(tmp).iterdir()), [])


@unittest.skipIf(os.geteuid() == 0, "Private ledger requires ordinary user")
class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name).resolve()
        self.runtime = Mock(mode="direct")
        self.runtime.ready.return_value = True
        self.evidence = dict(health="failed", dependency="unknown", maintenance="no",
            restart="unknown", recent_change="unknown", service_error="unknown",
            unit_result="exit-code", dependency_unit_state="not_configured",
            observed_at_epoch=int(time.time()))
        self.uid = os.geteuid() + 1
        self.broker = bridge.Broker(self.directory, self.uid, self.runtime)
        self.request = {"op": "investigate", "mode": "direct", "evidence": self.evidence}
        self.runtime.investigate.return_value = {"status": "completed", "result": dict(
            observations=self.evidence, decision="escalate", execution_authorized=False,
            diagnostic_execution_authorized=False, model_mode="direct", model_status="advisory_only",
            advice=diag.baseline_advice(self.evidence))}

    def test_ready_does_not_infer(self):
        self.assertEqual(self.broker.dispatch({"op":"ready","mode":"direct"}), {"status":"ready"})
        self.runtime.investigate.assert_not_called()

    def test_valid_completed_result_releases_marker(self):
        def investigate(evidence):
            self.assertTrue((self.directory / bridge.MARKER).exists())
            return self.runtime.investigate.return_value
        self.runtime.investigate.side_effect = investigate
        self.assertEqual(self.broker.dispatch(self.request)["status"], "completed")
        self.assertFalse((self.directory / bridge.MARKER).exists())

    def test_uncertainty_persists_across_restart(self):
        self.runtime.investigate.return_value = {"status":"uncertain"}
        self.assertEqual(self.broker.dispatch(self.request), bridge.UNCERTAIN)
        self.assertTrue((self.directory / bridge.MARKER).exists())
        new = bridge.Broker(self.directory, self.uid, self.runtime)
        self.assertEqual(new.dispatch({"op":"ready","mode":"direct"}), bridge.UNCERTAIN)
        self.assertEqual(new.dispatch(self.request), bridge.UNCERTAIN)
        self.runtime.investigate.assert_called_once()

    def test_invalid_result_preserves_marker(self):
        self.runtime.investigate.return_value["result"]["execution_authorized"] = True
        with self.assertRaises(ValueError):
            self.broker.dispatch(self.request)
        self.assertTrue((self.directory / bridge.MARKER).exists())

    def test_not_started_releases_marker(self):
        self.runtime.investigate.return_value = {"status":"not_started"}
        self.assertEqual(self.broker.dispatch(self.request), {"status":"not_started"})
        self.assertFalse((self.directory / bridge.MARKER).exists())

    def test_bad_mode_operation_and_extra_fields_refused(self):
        for request in (self.request | {"mode":"thinking"}, self.request | {"command":"restart"},
                        self.request | {"op":"reset"}):
            self.assertEqual(self.broker.dispatch(request), bridge.UNCERTAIN)
        self.runtime.investigate.assert_not_called()

    def test_ineligible_or_stale_evidence_refused(self):
        for fields in ({"maintenance":"yes"}, {"observed_at_epoch":1},
                       {"dependency_unit_state":"failed"}, {"unit_result":"oom-kill"}):
            with self.assertRaises(ValueError):
                self.broker.dispatch(self.request | {"evidence":self.evidence | fields})
        self.runtime.investigate.assert_not_called()

    def test_peer_rejection_on_actual_unix_socket(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right:
            self.assertEqual(bridge.peer_uid(right), os.geteuid())
            bridge.send(left, self.request, bridge.MAX_REQUEST)
            self.broker.serve(right)
        self.runtime.investigate.assert_not_called()

    def test_unix_packet_round_trip(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right:
            # The test runs both sides under one UID. Production requires distinct UIDs.
            with patch.object(bridge, "peer_uid", return_value=self.uid):
                bridge.send(left, self.request, bridge.MAX_REQUEST)
                self.broker.serve(right)
                self.assertEqual(bridge.receive(left, ledger.MAX_RESULT)["status"], "completed")

    def test_oversized_packet_rejected(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right:
            left.send(b"x" * (bridge.MAX_REQUEST + 1))
            with self.assertRaises(ValueError):
                bridge.receive(right, bridge.MAX_REQUEST)

    def test_duplicate_json_keys_rejected(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right:
            left.send(b'{"op":"ready","op":"investigate"}')
            with self.assertRaises(ValueError):
                bridge.receive(right, bridge.MAX_REQUEST)

    def test_untrusted_endpoint_refused(self):
        path = self.directory / "socket"
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(str(path))
            self.assertFalse(bridge.BrokerRuntime(path, "direct").ready())

    def test_existing_marker_symlink_never_removed(self):
        marker = self.directory / bridge.MARKER
        marker.symlink_to(self.directory / "missing")
        self.assertEqual(self.broker.dispatch(self.request), bridge.UNCERTAIN)
        self.assertTrue(marker.is_symlink())
        self.runtime.investigate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
