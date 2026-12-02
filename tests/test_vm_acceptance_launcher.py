"""Pure launcher acceptance; no KVM, host paths, shell or network used."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import vm_acceptance_launcher as vm


class LauncherTests(unittest.TestCase):
    def test_fixed_fixture_and_seed(self):
        data = b"synthetic archive"
        for key, (entry, marker) in vm.FIXTURES.items():
            seed, meta = vm.seed_payload(data, "a" * 40, key, "b" * 32)
            cfg = json.loads(seed.split("\n", 1)[1])
            self.assertEqual(json.loads(meta)["local-hostname"], "awtserver-agent-test")
            self.assertEqual(base64.b64decode(cfg["write_files"][0]["content"]), data)
            script = cfg["write_files"][1]["content"]
            self.assertIn(entry + "' --confirm-vm", script)
            self.assertIn(hashlib.sha256(data).hexdigest(), script)
            self.assertNotIn("--confirm-local-mail", script)
            self.assertEqual(cfg["runcmd"], [["/bin/bash", cfg["write_files"][1]["path"]]])
            self.assertTrue(vm.result_ok(0, marker + "\nAWTSERVER_ACCEPTANCE_GUEST_STATUS=0", key))

    def test_reject_unknown_fixture_or_argument_injection(self):
        for rev, fixture, identifier in (("a"*40, "../../arbitrary", "b"*32),
                                         ("a"*39+"'", "agent", "b"*32),
                                         ("a"*40, "agent", "b"*31+";")):
            with self.assertRaises(ValueError):
                vm.seed_payload(b"test", rev, fixture, identifier)

    def test_exact_completion_evidence(self):
        mark = vm.FIXTURES["notifications"][1]
        good = mark + "\nAWTSERVER_ACCEPTANCE_GUEST_STATUS=0\n"
        for status, output in ((1, good), (0, "prefix " + good),
                               (0, good + good), (0, mark),
                               (0, good + "AWTSERVER_ACCEPTANCE_GUEST_STATUS=1\n")):
            self.assertFalse(vm.result_ok(status, output, "notifications"))

    def test_archive_checksum_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "source.tar.gz"
            data = b"synthetic archive"
            path.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            self.assertEqual(vm.archive_bytes(path, digest), data)
            with self.assertRaises(ValueError):
                vm.archive_bytes(path, "0"*64)
            link = path.with_name("link")
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                vm.archive_bytes(link, digest)


if __name__ == "__main__":
    unittest.main()
