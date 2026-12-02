"""Read-only Docker query and persistent sampled history fixture tests."""
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"awtserver"))
import awtserver_agent_docker_inventory_vm as inv

A = "sha256:"+"a"*64
B = "sha256:"+"b"*64
CID = "c"*64
SCOPE = "1"*64


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.policy = dict(scope=SCOPE,retention_seconds=86400,max_gap_seconds=3600,
                           protected=[],rollback=[],future=[])
        self.sample = dict(images=[dict(id=A,tagged=False,has_digest=False,parent=None)],
                           dangling=[A],containers=[])

    def test_double_sample(self):
        with patch.object(inv,"scope",return_value=SCOPE), patch.object(inv,"sample",return_value=self.sample) as call:
            result = inv.collect(self.policy)
        self.assertEqual(call.call_count,2)
        self.assertEqual(result["images"],self.sample["images"])

    def test_inventory_change_refused(self):
        changed = copy.deepcopy(self.sample)
        changed["containers"] = [dict(id=CID,image=A)]
        with patch.object(inv,"scope",return_value=SCOPE), patch.object(inv,"sample",side_effect=[self.sample,changed]):
            with self.assertRaises(ValueError):
                inv.collect(self.policy)

    def test_foreign_scope_before_inventory(self):
        with patch.object(inv,"scope",return_value="2"*64), patch.object(inv,"sample") as call:
            with self.assertRaises(ValueError):
                inv.collect(self.policy)
            call.assert_not_called()

    def test_known_model_protection_required(self):
        self.sample["images"][0]["id"] = inv.PINNED
        self.sample["dangling"] = [inv.PINNED]
        with patch.object(inv,"scope",return_value=SCOPE), patch.object(inv,"sample",return_value=self.sample):
            with self.assertRaises(ValueError):
                inv.collect(self.policy)
            self.policy["protected"] = [inv.PINNED]
            self.assertTrue(inv.collect(self.policy)["protection_complete"])

    def test_real_format_projection_and_all_container_selection(self):
        replies = [f"{A}\n{B}\n{A}\n".encode(), f"{A}\n".encode(),f"{CID}\n".encode(),
                   f'["{A}",null,[],""]\n["{B}",["fixture:tag"],null,""]\n'.encode(),
                   f'["{CID}","{A}"]\n'.encode()]
        with patch.object(inv,"docker",side_effect=replies) as query:
            result = inv.sample(time.monotonic()+30)
        self.assertEqual(result["containers"],[dict(id=CID,image=A)])
        self.assertFalse(result["images"][0]["tagged"])
        self.assertTrue(result["images"][1]["tagged"])
        self.assertIn("--all",query.call_args_list[2].args)
        self.assertEqual(query.call_args_list[3].args[:2],("image","inspect"))

    def test_missing_inspect_row_refused(self):
        with patch.object(inv,"docker",return_value=b""):
            with self.assertRaises(ValueError):
                inv.inspect_rows("image",[A],"fixed",time.monotonic()+30)

    def test_bad_json_refused(self):
        with self.assertRaises(ValueError):
            inv.parse(b'{"key":1,"key":2}')

    def test_guard_precedes_docker(self):
        with patch.object(inv,"guard",side_effect=ValueError("guard")), patch.object(inv,"docker") as call:
            self.assertEqual(inv.main(["scope","--confirm-vm"]),1)
            call.assert_not_called()


class HistoryTests(unittest.TestCase):
    # State I/O tests run in an ordinary CI user's private temp directory.
    # Root ownership validation is independently tested; only the read helper
    # is substituted here, not the actual lock/atomic replacement.
    def setUp(self):
        CollectorTests.setUp(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(inv,"STATE",Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)
        self.path = inv.STATE/"history.json"
        import json
        (inv.STATE/"policy.json").write_text(json.dumps(self.policy))
        p = patch.object(inv,"private_json",side_effect=lambda path:inv.parse(path.read_bytes()))
        p.start()
        self.addCleanup(p.stop)

    def snapshot(self):
        return dict(scope=SCOPE,observed_at=int(time.time()),complete=True,
                    protection_complete=True,**self.sample)

    def test_success_persists(self):
        with patch.object(inv,"collect",side_effect=lambda policy:self.snapshot()):
            first = inv.poll()
            second = inv.poll()
        self.assertEqual(first["history"]["first_seen"],second["history"]["first_seen"])
        self.assertEqual(inv.parse(self.path.read_bytes())["state"],"valid")
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)

    def test_failed_collection_invalidates(self):
        with patch.object(inv,"collect",side_effect=lambda policy:self.snapshot()):
            inv.poll()
        with patch.object(inv,"collect",side_effect=ValueError("failed")):
            with self.assertRaises(ValueError):
                inv.poll()
        self.assertEqual(inv.parse(self.path.read_bytes()),dict(schema=1,state="invalidated",history=None))

    def test_interrupted_collection_blocks_replay(self):
        with patch.object(inv,"collect",side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                inv.poll()
        self.assertEqual(inv.parse(self.path.read_bytes())["state"],"pending")
        with patch.object(inv,"collect") as call:
            with self.assertRaises(ValueError):
                inv.poll()
            call.assert_not_called()

    def test_interrupted_write_preserved(self):
        marker = inv.STATE/"history.new"
        marker.write_bytes(b"evidence")
        with patch.object(inv,"collect") as call:
            with self.assertRaises(ValueError):
                inv.poll()
            call.assert_not_called()
        self.assertEqual(marker.read_bytes(),b"evidence")


if __name__ == "__main__":
    unittest.main()
