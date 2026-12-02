"""Native capacity accounting and mount identity, no host mutations."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_storage_pressure as pressure


def stats(**changes):
    return SimpleNamespace(**(dict(f_blocks=100, f_bfree=25, f_bavail=20,
        f_frsize=1024, f_files=100, f_ffree=60, f_favail=60, f_flag=0) | changes))


class PressureTests(unittest.TestCase):
    def test_reserved_blocks_and_df_rounding(self):
        result = pressure.classify(stats(), False)
        self.assertEqual(result["bytes"], dict(total=102400, used=76800, free=25600,
            available=20480, reserved=5120, used_percent=79))
        self.assertEqual(result["state"], "below_recovery_threshold")

    def test_real_incident_fixture(self):
        result = pressure.classify(stats(f_blocks=218, f_bfree=26, f_bavail=15), False)
        self.assertEqual(result["bytes"]["used_percent"], 93)
        self.assertEqual(result["pressure"], ["capacity"])
        result = pressure.classify(stats(f_blocks=218, f_bfree=68, f_bavail=57), False)
        self.assertEqual(result["bytes"]["used_percent"], 73)
        self.assertEqual(result["state"], "below_recovery_threshold")

    def test_inode_and_read_only_pressure(self):
        self.assertEqual(pressure.classify(stats(f_ffree=10, f_favail=10),False)["pressure"],["inodes"])
        self.assertEqual(pressure.classify(stats(),True)["pressure"],["read_only"])
        self.assertEqual(pressure.classify(stats(f_flag=os.ST_RDONLY),False)["pressure"],["read_only"])

    def test_threshold_band_not_recovery(self):
        self.assertEqual(pressure.classify(stats(f_bfree=20,f_bavail=17),False)["state"],"between_thresholds")

    def test_exact_threshold(self):
        self.assertEqual(pressure.classify(stats(f_bfree=15,f_bavail=15),False)["pressure"],["capacity"])
        self.assertEqual(pressure.classify(stats(f_bfree=20,f_bavail=20),False)["state"],"below_recovery_threshold")

    def test_bad_accounting(self):
        for changes in (dict(f_blocks=0),dict(f_bavail=-1),dict(f_bavail=26),
                        dict(f_frsize=0),dict(f_files=0),dict(f_ffree=101),
                        dict(f_bfree=100,f_bavail=0)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                pressure.classify(stats(**changes),False)

    def test_invalid_selection(self):
        for device, fstype, high, recovery in (("abc","ext4",85,80),("8:2","overlay",85,80),
                                               ("8:2","ext4",80,80),("8:2","ext4",100,80)):
            with self.assertRaises(ValueError):
                pressure.observe_root(device,fstype,high,recovery)

    def test_actual_kernel_descriptor_identity(self):
        # CI may use overlay or a subtree mount. This is not acceptance
        # of overlay as a supported enrolled root filesystem.
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            dev = os.fstat(fd).st_dev
            try:
                actual = pressure.identity(fd)
            except ValueError as exc:
                if str(exc) != "Subtree root mount is unsupported":
                    raise
                return
            self.assertEqual(actual[1],f"{os.major(dev)}:{os.minor(dev)}")
            self.assertGreater(actual[0],0)
        finally:
            os.close(fd)

    def test_changed_identity_fails_closed(self):
        with patch.object(pressure,"identity",side_effect=[(10,"8:2","ext4",False),(11,"8:2","ext4",False)]), \
             patch.object(pressure.os,"fstatvfs",return_value=stats()):
            result = pressure.observe_root("8:2","ext4")
        self.assertEqual(result["state"],"unavailable")
        self.assertNotIn("bytes",result)
        self.assertFalse(result["incident_closure_authorized"])

    def test_wrong_device_and_io_error(self):
        with patch.object(pressure,"identity",return_value=(10,"8:3","ext4",False)), \
             patch.object(pressure.os,"fstatvfs") as sample:
            self.assertEqual(pressure.observe_root("8:2","ext4")["state"],"unavailable")
            sample.assert_not_called()
        with patch.object(pressure,"identity",side_effect=OSError):
            self.assertEqual(pressure.observe_root("8:2","ext4")["state"],"unavailable")

    def test_observation_does_not_grant_authority(self):
        with patch.object(pressure,"identity",return_value=(10,"8:2","ext4",False)), \
             patch.object(pressure.os,"fstatvfs",return_value=stats()):
            result = pressure.observe_root("8:2","ext4")
        self.assertEqual(result["identity_scope"],"current_mount_namespace")
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["incident_closure_authorized"])

    def test_advisory_current_root_no_enrollment_or_identifiers(self):
        with patch.object(pressure, "identity", return_value=(10, "8:2", "ext4", False)), \
                patch.object(pressure.os, "fstatvfs", return_value=stats(f_blocks=218, f_bfree=26, f_bavail=15)):
            result = pressure.observe_current_root()
        self.assertEqual(result["observation_state"], "capacity_observed")
        self.assertEqual(result["bytes"]["used_percent"], 93)
        self.assertEqual(result["pressure"], ["capacity"])
        self.assertEqual(result["identity_scope"], "current_mount_namespace")
        self.assertFalse(result["enrolled_policy"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["incident_closure_authorized"])
        self.assertNotIn("device", result)
        self.assertNotIn("mount_id", result)

    def test_advisory_unavailable_on_unsupported_or_changed_mount(self):
        for identities in (
                [(10, "8:2", "overlay", False)],
                [(10, "8:2", "ext4", False), (11, "8:2", "ext4", False)],
                [OSError("private sentinel")]):
            with self.subTest(identities=identities), \
                    patch.object(pressure, "identity", side_effect=identities), \
                    patch.object(pressure.os, "fstatvfs", return_value=stats()):
                result = pressure.observe_current_root()
            self.assertEqual(result["observation_state"], "source_unavailable")
            self.assertNotIn("bytes", result)
            self.assertNotIn("private sentinel", str(result))
            self.assertFalse(result["execution_authorized"])

    def test_clock_regression_and_stale_sample(self):
        for samples in ([100,99,99],[100,131,131]):
            with patch.object(pressure,"identity",return_value=(10,"8:2","ext4",False)), \
                 patch.object(pressure.os,"fstatvfs",return_value=stats()), \
                 patch.object(pressure.time,"time",side_effect=samples):
                self.assertEqual(pressure.observe_root("8:2","ext4")["state"],"unavailable")


if __name__ == "__main__":
    unittest.main()
