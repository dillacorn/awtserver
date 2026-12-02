"""Offline VM owner boundary tests; no real privileged runtime."""
from contextlib import nullcontext
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_runtime_owner_vm as owner
import awtserver_agent_service_broker as bridge
import awtserver_agent_diagnostics as diag


class OwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        for name, value in (("STATE", self.state), ("guard", None), ("gate", nullcontext())):
            p = patch.object(owner, name, value) if name == "STATE" else patch.object(owner, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.instance = owner.Owner(1234)
        self.evidence = dict(health="failed", dependency="unknown", maintenance="no",
            restart="unknown", recent_change="unknown", service_error="unknown",
            unit_result="exit-code", dependency_unit_state="not_configured",
            observed_at_epoch=int(time.time()))
        self.request = {"op":"investigate","mode":"direct","evidence":self.evidence}
        self.marker = self.state / owner.MARKER

    def test_peer_denial_before_dispatch(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right, patch.object(bridge, "peer_uid", return_value=1235), patch.object(self.instance,"dispatch") as dispatch:
            self.instance.serve(right)
            dispatch.assert_not_called()

    def test_guard_precedes_runtime(self):
        with patch.object(owner,"guard",side_effect=ValueError("guard")), patch.object(owner.runtime,"investigate") as invoke:
            with self.assertRaises(ValueError):
                self.instance.dispatch(self.request)
            invoke.assert_not_called()

    def test_ready_does_not_start_inference(self):
        with patch.object(owner,"ready",return_value=True), patch.object(owner.runtime,"investigate") as invoke:
            self.assertEqual(self.instance.dispatch({"op":"ready","mode":"direct"}),{"status":"ready"})
            invoke.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_bad_request_never_invokes(self):
        with patch.object(owner.runtime,"investigate") as invoke:
            for request in (self.request | {"image":"latest"}, self.request | {"op":"reset"},
                            self.request | {"mode":"thinking"}):
                self.assertEqual(self.instance.dispatch(request),bridge.UNCERTAIN)
            with self.assertRaises(ValueError):
                self.instance.dispatch(self.request | {"evidence":self.evidence | {"maintenance":"yes"}})
            invoke.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_completed_after_cleanup_clears_marker(self):
        def invoke(*args, **kwargs):
            self.assertTrue(self.marker.is_file())
            self.assertEqual(args, ("direct",self.evidence,True))
            self.assertEqual(kwargs, {"offline_import":True})
            return {"status":"completed","result":dict(observations=self.evidence,
                decision="escalate",execution_authorized=False,diagnostic_execution_authorized=False,
                model_mode="direct",model_status="advisory_only",advice=diag.baseline_advice(self.evidence))}
        with patch.object(owner.runtime,"investigate",side_effect=invoke):
            self.assertEqual(self.instance.dispatch(self.request)["status"],"completed")
        self.assertFalse(self.marker.exists())

    def test_uncertain_survives_owner_restart(self):
        with patch.object(owner.runtime,"investigate",return_value=bridge.UNCERTAIN) as invoke:
            self.assertEqual(self.instance.dispatch(self.request),bridge.UNCERTAIN)
            self.assertTrue(self.marker.is_file())
            new = owner.Owner(1234)
            self.assertEqual(new.dispatch(self.request),bridge.UNCERTAIN)
            self.assertEqual(new.dispatch({"op":"ready","mode":"direct"}),bridge.UNCERTAIN)
            invoke.assert_called_once()

    def test_exception_preserves_marker(self):
        with patch.object(owner.runtime,"investigate",side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.instance.dispatch(self.request)
        self.assertTrue(self.marker.is_file())

    def test_not_started_clears_marker(self):
        with patch.object(owner.runtime,"investigate",return_value={"status":"not_started"}):
            self.assertEqual(self.instance.dispatch(self.request),{"status":"not_started"})
        self.assertFalse(self.marker.exists())

    def test_foreign_marker_preserved(self):
        self.marker.symlink_to(self.state / "absent")
        with patch.object(owner.runtime,"investigate") as invoke:
            self.assertEqual(self.instance.dispatch(self.request),bridge.UNCERTAIN)
            invoke.assert_not_called()
        self.assertTrue(self.marker.is_symlink())

    def test_adapter_fixed_endpoint_mode_and_budget(self):
        adapter = bridge.VMOwnerRuntime("direct")
        self.assertEqual(adapter.path,bridge.VM_OWNER_SOCKET)
        with patch.object(adapter,"_call",return_value={"status":"ready"}) as call:
            self.assertTrue(adapter.ready())
            call.assert_called_once_with({"op":"ready","mode":"direct"},90)
        with patch.object(adapter,"_call",return_value=bridge.UNCERTAIN) as call:
            adapter.investigate(self.evidence)
            call.assert_called_once_with(self.request,480)
        with self.assertRaises(ValueError):
            bridge.VMOwnerRuntime("thinking")
        with patch.object(bridge.BrokerRuntime,"_call",return_value=bridge.UNCERTAIN) as call:
            bridge.BrokerRuntime(Path("/unused"),"direct",managed=True).investigate(self.evidence)
            call.assert_called_once_with(self.request,500)


if __name__ == "__main__":
    unittest.main()
