"""Offline cleanup preview; no Docker client or deletion."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_docker_preview as preview

A, B, C, D, E, F, G = ("sha256:" + x * 64 for x in "abcdef0")
SCOPE = "1" * 64
CID = "2" * 64


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.now = 100000
        self.policy = dict(scope=SCOPE, retention_seconds=86400, max_gap_seconds=3600,
                           protected=[C], rollback=[D], future=[E])
        self.snapshot = dict(scope=SCOPE, observed_at=self.now, complete=True,
            protection_complete=True, images=[
                dict(id=i, tagged=False, has_digest=False, parent=None)
                for i in (A,B,C,D,E,F,G)], dangling=[A,B,C,D,E,F,G],
            containers=[dict(id=CID,image=B)])
        self.snapshot["images"][5]["has_digest"] = True
        self.snapshot["images"][6]["parent"] = F

    def run_preview(self, prior=None):
        result = preview.preview(self.policy,self.snapshot,prior,now=self.now)
        self.assertIs(result["execution_authorized"],False)
        self.assertIs(result["continuous_disuse_verified"],False)
        return result

    def advance(self, seconds):
        self.now += seconds
        self.snapshot["observed_at"] = self.now

    def mature(self):
        result = self.run_preview()
        for _ in range(24):
            self.advance(3600)
            result = self.run_preview(result["history"])
        return result

    def test_full_retention_preview(self):
        result = self.mature()
        self.assertEqual({x["image_id"] for x in result["candidates"]},{A,G})
        self.assertEqual(result["candidates"][0]["sampled_unused_seconds"],86400)
        excluded = {x["image_id"]:x["reasons"] for x in result["excluded"]}
        self.assertIn("container_reference",excluded[B])
        for image in (C,D,E):
            self.assertIn("protected_or_retained",excluded[image])
        self.assertIn("digest_reference",excluded[F])
        self.assertIn("parent_image",excluded[F])

    def test_first_observation_never_mature(self):
        result = self.run_preview()
        self.assertEqual(result["candidates"],[])
        self.assertEqual(result["history"]["first_seen"],{A:self.now,G:self.now})

    def test_reuse_resets_age(self):
        result = self.mature()
        self.advance(1)
        self.snapshot["containers"].append(dict(id="3"*64,image=A))
        reused = self.run_preview(result["history"])
        self.assertNotIn(A,reused["history"]["first_seen"])
        self.snapshot["containers"].pop()
        self.advance(1)
        new = self.run_preview(reused["history"])
        self.assertEqual(new["history"]["first_seen"][A],self.now)
        self.assertNotIn(A,{x["image_id"] for x in new["candidates"]})

    def test_tagging_resets_age(self):
        result = self.mature()
        self.advance(1)
        self.snapshot["images"][0]["tagged"] = True
        self.snapshot["dangling"].remove(A)
        tagged = self.run_preview(result["history"])
        self.assertNotIn(A,tagged["history"]["first_seen"])
        self.snapshot["images"][0]["tagged"] = False
        self.snapshot["dangling"].append(A)
        self.advance(1)
        self.assertEqual(self.run_preview(tagged["history"])["history"]["first_seen"][A],self.now)

    def test_observation_gap(self):
        result = self.mature()
        self.advance(3601)
        result = self.run_preview(result["history"])
        self.assertEqual(result["history_status"],"observation_gap")
        self.assertEqual(result["candidates"],[])

    def test_policy_change_resets_age(self):
        result = self.mature()
        self.advance(1)
        self.policy["rollback"].append(A)
        result = self.run_preview(result["history"])
        self.assertEqual(result["history_status"],"policy_changed")
        self.assertEqual(result["candidates"],[])
        self.assertNotIn(A,result["history"]["first_seen"])

    def test_foreign_scope_and_incomplete_evidence(self):
        original = copy.deepcopy(self.snapshot)
        for changes in (dict(scope="4"*64),dict(complete=False),dict(protection_complete=False),
                        dict(observed_at=self.now-31),dict(observed_at=self.now+1)):
            self.snapshot = original | changes
            result = self.run_preview()
            self.assertEqual(result["status"],"review_required")
            self.assertIsNone(result["history"])
            self.assertEqual(result["candidates"],[])

    def test_missing_protected_identity(self):
        self.policy["protected"].append("sha256:"+"9"*64)
        self.assertIsNone(self.run_preview()["history"])

    def test_duplicate_and_unknown_references(self):
        original = copy.deepcopy(self.snapshot)
        for changes in (dict(dangling=[A,A]),dict(images=original["images"]+[original["images"][0]]),
                        dict(containers=[dict(id=CID,image="sha256:"+"9"*64)]),
                        dict(containers=original["containers"]*2)):
            self.snapshot = original | changes
            with self.assertRaises(ValueError):
                self.run_preview()

    def test_invalid_image_and_conflicting_tag(self):
        self.snapshot["images"][0]["tagged"] = True
        with self.assertRaises(ValueError):
            self.run_preview()
        self.snapshot["images"][0]["id"] = "latest"
        with self.assertRaises(ValueError):
            self.run_preview()

    def test_clock_regression(self):
        previous = self.run_preview()["history"]
        self.advance(-1)
        with self.assertRaises(ValueError):
            self.run_preview(previous)

    def test_invalid_history_and_policy(self):
        previous = self.run_preview()["history"]
        previous["first_seen"][A] = self.now+1
        with self.assertRaises(ValueError):
            self.run_preview(previous)
        self.policy["retention_seconds"] = 0
        with self.assertRaises(ValueError):
            self.run_preview()

    def test_policy_list_order_does_not_reset(self):
        self.policy["protected"] = [C,D]
        result = self.run_preview()
        self.policy["protected"].reverse()
        self.advance(1)
        self.assertEqual(self.run_preview(result["history"])["history_status"],"retained")

    def test_input_unchanged(self):
        old = copy.deepcopy((self.policy,self.snapshot))
        self.run_preview()
        self.assertEqual(old,(self.policy,self.snapshot))


if __name__ == "__main__":
    unittest.main()
