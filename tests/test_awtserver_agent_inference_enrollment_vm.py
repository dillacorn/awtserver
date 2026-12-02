"""Fixed managed direct VM enrollment contract, without model execution."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"awtserver"))
import awtserver_agent_inference_enrollment_vm as e


class Enrollment(unittest.TestCase):
    def test_distinct_nonroot_peer_identities(self):
        for worker,broker in ((0,1001),(1000,1000),(65534,1000),(1000,65532),(True,1000)):
            with self.assertRaises(ValueError):
                e.unit_payloads(worker,broker)
        units=e.unit_payloads(2000,2001)
        self.assertEqual(set(units),set(e.UNIT_NAMES))
        self.assertIn(b"--worker-uid 2000 --mode direct --vm-owner",units[e.BROKER_SERVICE])
        self.assertIn(b"--confirm-vm --broker-uid 2001",units[e.OWNER_SERVICE])
        self.assertIn(b"SocketGroup=awtserver-investigation",units[e.BROKER_SOCKET])
        self.assertIn(b"SocketGroup=awtserver-inference-broker",units[e.OWNER_SOCKET])
        self.assertIn(b"PrivateNetwork=yes",units[e.BROKER_SERVICE])
        self.assertNotIn(b"docker.sock",units[e.OWNER_SOCKET])

    def test_guard_before_runtime_access(self):
        with patch.object(e,"guard",side_effect=ValueError("wrong host")), \
                patch.object(e.identities,"dedicated_identity") as identity:
            with self.assertRaises(ValueError):
                e.verify()
            identity.assert_not_called()

    def test_provision_and_activate_guard_before_state_access(self):
        for action in (e.provision,e.activate):
            with patch.object(e,"guard") as guard,patch.object(e.pilot,"lifecycle_lock") as lock:
                with self.assertRaises(ValueError):
                    action(False)
                guard.assert_not_called()
                lock.assert_not_called()
            with patch.object(e,"guard",side_effect=ValueError("wrong host")), \
                    patch.object(e.pilot,"lifecycle_lock") as lock:
                with self.assertRaises(ValueError):
                    action(True)
                lock.assert_not_called()

    def test_existing_artifact_refuses_before_creation(self):
        from contextlib import nullcontext
        import awtserver_agent_components as c
        with patch.object(e,"guard"),patch.object(e.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(c,"installed"),patch.object(c,"stopped"), \
                patch.object(e.identities,"dedicated_identity",return_value=(1000,1000)), \
                patch.object(e.identities,"exact_directory"), \
                patch.object(e,"absent",side_effect=ValueError("foreign")), \
                patch.object(e,"create_directory") as write:
            with self.assertRaises(ValueError):
                e.provision(True)
            write.assert_not_called()

    def test_activation_receipt_refusal_and_only_two_socket_starts(self):
        from contextlib import nullcontext
        import awtserver_agent_components as c
        with patch.object(e,"guard"),patch.object(e.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(c,"installed"),patch.object(c,"stopped"), \
                patch.object(e,"verify"),patch.object(e,"runtime_prerequisites"), \
                patch.object(e,"verify_receipt",side_effect=ValueError("changed")), \
                patch.object(e.pilot,"run") as run:
            with self.assertRaises(ValueError):
                e.activate(True)
            run.assert_not_called()
        with patch.object(e,"guard"),patch.object(e.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(c,"installed"),patch.object(c,"stopped"), \
                patch.object(e,"verify"),patch.object(e,"runtime_prerequisites"), \
                patch.object(e,"verify_receipt"),patch.object(e.pilot,"run") as run:
            report=e.activate(True)
            self.assertFalse(report["model_started"])
            self.assertFalse(report["boot_enabled"])
            self.assertEqual([call.args for call in run.call_args_list],[
                ("/usr/bin/systemctl","start","--",e.OWNER_SOCKET),
                ("/usr/bin/systemctl","start","--",e.BROKER_SOCKET)])

    def test_unrecognized_unit_refusal(self):
        with patch.object(e.pilot,"trusted_bytes") as read:
            with self.assertRaises(ValueError):
                e.check_unit("unrelated.service",b"")
            read.assert_not_called()

    def test_unit_override_refused(self):
        with patch.object(e.pilot,"trusted_bytes",return_value=b"expected"), \
                patch.object(e.pilot,"run",return_value="DropInPaths=/etc/systemd/system/foreign.conf\n"):
            with self.assertRaises(ValueError):
                e.check_unit(e.OWNER_SERVICE,b"expected")


if __name__=="__main__":
    unittest.main()
