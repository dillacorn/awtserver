"""Real cooperative directory locks and durable VM maintenance records."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_docker_inventory_vm as inv
import awtserver_agent_docker_maintenance_vm as maintenance
import awtserver_agent_docker_preview as rules
import awtserver_agent_runtime_vm as runtime

SCOPE = "1" * 64
IMAGE = "sha256:" + "a" * 64


class WindowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.policy = dict(scope=SCOPE, retention_seconds=86400,
                           max_gap_seconds=3600, protected=[], rollback=[], future=[])
        self.write("policy.json", self.policy)
        for obj, name, kwargs in (
                (inv, "STATE", dict(new=self.directory)),
                (inv, "guard", dict(return_value=None)),
                (maintenance.pilot, "trusted_bytes", dict(return_value=b"trusted")),
                (inv, "scope", dict(return_value=SCOPE)),
                (inv, "private_json", dict(side_effect=lambda path: inv.parse(path.read_bytes())))):
            p = patch.object(obj, name, **kwargs)
            mock = p.start()
            self.addCleanup(p.stop)
            if name == "scope":
                self.scope = mock

    def write(self, name, value):
        (self.directory / name).write_text(json.dumps(value))

    def read(self, name):
        return inv.parse((self.directory / name).read_bytes())

    def mature(self):
        now = int(time.time())
        history = dict(policy_key=rules.policy_key(self.policy)[0],
                       last_seen=now, first_seen={IMAGE: now-86400})
        self.write("history.json", dict(schema=1, state="valid", history=history))
        return history

    def snapshot(self):
        return dict(scope=SCOPE, observed_at=int(time.time()), complete=True,
                    protection_complete=True, images=[
                        dict(id=IMAGE, tagged=False, has_digest=False, parent=None)],
                    dangling=[IMAGE], containers=[])

    def test_window_invalidates_prior_age(self):
        old = self.mature()
        with maintenance.window("watchtower", confirmed=True) as identifier:
            pending = self.read("maintenance.json")
            self.assertEqual(pending["window_id"], identifier)
            self.assertEqual(pending["state"], "pending")
            self.assertEqual(self.read("history.json")["history"], old)
            self.assertEqual(self.read("history.json")["state"], "pending")
            with self.assertRaises(BlockingIOError):
                inv.poll()
        self.assertEqual(self.read("maintenance.json")["state"], "completed")
        self.assertEqual(self.read("history.json"),dict(schema=1,state="invalidated",history=None))
        with patch.object(inv, "collect", return_value=self.snapshot()):
            report = inv.poll()
        self.assertEqual(report["candidates"], [])
        self.assertFalse(report["continuous_disuse_verified"])
        self.assertFalse(report["execution_authorized"])
        self.assertEqual((self.directory/"maintenance.json").stat().st_mode & 0o777,0o600)

    def test_interrupted_window_blocks_replay(self):
        self.mature()
        with self.assertRaises(KeyboardInterrupt):
            with maintenance.window("compose", confirmed=True):
                raise KeyboardInterrupt
        self.assertEqual(self.read("maintenance.json")["state"],"pending")
        before = (self.directory/"history.json").read_bytes()
        with patch.object(inv,"collect") as collect:
            with self.assertRaises(ValueError):
                inv.poll()
            collect.assert_not_called()
        with self.assertRaises(ValueError):
            with maintenance.window("backup", confirmed=True):
                self.fail("Replayed interrupted window")
        self.assertEqual((self.directory/"history.json").read_bytes(),before)

    def test_conflicting_maintenance_window(self):
        with maintenance.window("image_pull",confirmed=True):
            with self.assertRaises(BlockingIOError):
                with maintenance.window("image_build",confirmed=True):
                    self.fail("Conflicting window entered")

    def test_preview_lock_blocks_maintenance(self):
        with inv.lock():
            with self.assertRaises(BlockingIOError):
                with maintenance.window("compose",confirmed=True):
                    self.fail("Maintenance entered during preview")

    def test_scope_mismatch_before_window(self):
        self.scope.return_value = "2"*64
        with self.assertRaises(ValueError):
            with maintenance.window("backup",confirmed=True):
                self.fail("Foreign scope")
        self.assertFalse((self.directory/"maintenance.json").exists())

    def test_scope_change_during_window(self):
        self.scope.side_effect = [SCOPE,"2"*64]
        with self.assertRaises(ValueError):
            with maintenance.window("compose",confirmed=True):
                pass
        self.assertEqual(self.read("maintenance.json")["state"],"pending")

    def test_policy_change_during_window(self):
        with self.assertRaises(ValueError):
            with maintenance.window("compose",confirmed=True):
                self.write("policy.json",dict(self.policy,retention_seconds=172800))
        self.assertEqual(self.read("maintenance.json")["state"],"pending")

    def test_failure_before_history_write(self):
        self.mature()
        with patch.object(inv,"save",side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                with maintenance.window("watchtower",confirmed=True):
                    self.fail("Entered before history commit")
        self.assertEqual(self.read("maintenance.json")["state"],"pending")
        with self.assertRaises(ValueError):
            inv.poll()

    def test_pending_preview_prevents_maintenance(self):
        self.write("history.json",dict(schema=1,state="pending",history=None))
        with self.assertRaises(ValueError):
            with maintenance.window("compose",confirmed=True):
                self.fail("Interrupted preview ignored")
        self.assertFalse((self.directory/"maintenance.json").exists())

    def runtime_evidence(self):
        return dict(health="failed", dependency="unknown", maintenance="no",
                    restart="unknown", recent_change="unknown", service_error="unknown",
                    unit_result="exit-code", dependency_unit_state="not_configured",
                    observed_at_epoch=int(time.time()))

    def test_runtime_actor_holds_real_preview_lock_through_exact_cleanup(self):
        self.mature()
        cid = "b" * 64
        calls = []
        def check_window():
            record = self.read("maintenance.json")
            self.assertEqual(record["actor"], "inference_runtime")
            self.assertEqual(record["state"], "pending")
            self.assertEqual(self.read("history.json")["state"], "pending")
            with self.assertRaises(BlockingIOError):
                inv.poll()
            with self.assertRaises(BlockingIOError):
                with maintenance.window("compose", confirmed=True):
                    self.fail("Compose entered during runtime")
        def docker(*args, **kwargs):
            check_window()
            calls.append(args[0])
            return {"info": b"2", "create": cid.encode(), "start": b"",
                    "exec": b""}[args[0]]
        def remove(actual, token):
            self.assertEqual(actual, cid)
            check_window()
            calls.append("remove")
        with patch.multiple(runtime, guard=lambda confirmed: None,
                            runtime_lock=lambda: nullcontext(),
                            model_directory=lambda: None,
                            staged_image=lambda: runtime.STAGED_IMAGE_ID,
                            matching_ids=lambda: [],
                            owned=lambda *_: {"State": {"Running": True, "Pid": 123}},
                            verify_config=lambda *_: None, verify_cgroup=lambda *_: None,
                            wait_ready=lambda *_: None, docker=docker,
                            run=lambda *a, **kw: b'{"status":"not_started"}',
                            remove_owned=remove), \
             patch.object(runtime.worker, "available_ram", return_value=True):
            self.assertEqual(runtime.investigate("direct", self.runtime_evidence(), True,
                                                 offline_import=True), {"status": "not_started"})
        self.assertEqual(calls, ["info", "create", "start", "exec", "remove"])
        self.assertEqual(self.read("maintenance.json")["state"], "completed")
        self.assertEqual(self.read("history.json"), dict(schema=1, state="invalidated", history=None))

    def test_runtime_refuses_contended_or_uncertain_window_before_docker(self):
        with patch.object(runtime, "guard"), \
             patch.object(runtime, "runtime_lock", return_value=nullcontext()), \
             patch.object(runtime.worker, "available_ram", return_value=True), \
             patch.object(runtime, "docker") as docker:
            with maintenance.window("backup", confirmed=True):
                with self.assertRaises(BlockingIOError):
                    runtime.investigate("direct", self.runtime_evidence(), True)
            with self.assertRaises(RuntimeError):
                with maintenance.window("compose", confirmed=True):
                    raise RuntimeError("interrupted")
            with self.assertRaises(ValueError):
                runtime.investigate("direct", self.runtime_evidence(), True)
            docker.assert_not_called()

    def test_runtime_uncertain_create_retains_maintenance_and_history(self):
        self.mature()
        with patch.object(runtime, "guard"), \
             patch.object(runtime, "runtime_lock", return_value=nullcontext()), \
             patch.object(runtime.worker, "available_ram", return_value=True), \
             patch.object(runtime, "model_directory"), \
             patch.object(runtime, "local_image", return_value=IMAGE), \
             patch.object(runtime, "matching_ids", return_value=[]), \
             patch.object(runtime, "docker", side_effect=[b"2", RuntimeError("lost create response")]), \
             patch.object(runtime, "remove_owned") as remove:
            with self.assertRaises(RuntimeError):
                runtime.investigate("direct", self.runtime_evidence(), True)
            remove.assert_not_called()
        self.assertEqual(self.read("maintenance.json")["actor"], "inference_runtime")
        self.assertEqual(self.read("maintenance.json")["state"], "pending")
        self.assertEqual(self.read("history.json")["state"], "pending")
        with self.assertRaises(ValueError):
            inv.poll()

    def test_runtime_without_preview_state_remains_inference_only(self):
        with patch.object(inv, "STATE", self.directory / "absent"), \
             patch.object(maintenance, "window") as window:
            with runtime.maintenance_context(True):
                pass
            window.assert_not_called()

    def test_existing_unsafe_preview_state_never_falls_back(self):
        path = self.directory / "linked"
        path.symlink_to(self.directory / "absent")
        with patch.object(inv, "STATE", path), \
             patch.object(maintenance, "window", side_effect=ValueError("unsafe")) as window:
            with self.assertRaises(ValueError):
                with runtime.maintenance_context(True):
                    self.fail("Fell back to uncoordinated runtime")
            window.assert_called_once_with("inference_runtime", confirmed=True)

    def test_foreign_actor_refused(self):
        with self.assertRaises(ValueError):
            with maintenance.window("arbitrary shell",confirmed=True):
                self.fail("Unregistered actor")
        self.assertFalse((self.directory/"maintenance.json").exists())

    def test_uncertain_marker_refused(self):
        marker = self.directory/"maintenance.new"
        marker.write_bytes(b"retain")
        with self.assertRaises(ValueError):
            inv.poll()
        self.assertEqual(marker.read_bytes(),b"retain")

    def test_malformed_completed_record_refused(self):
        self.write("maintenance.json",dict(schema=1,state="completed"))
        with self.assertRaises(ValueError):
            inv.poll()


if __name__ == "__main__":
    unittest.main()
