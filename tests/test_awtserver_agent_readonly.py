import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_readonly as readonly


def fixture():
    result = readonly.incidents.inspect_aio_log(
        b"[2026-01-02 03:45:06] snapraid-aio-script.sh: WARN: 'The array is NOT fully synced. Stopping the script.'\n")
    return {**result, "observation_state": "review_required", "tail_limited": False,
            "bytes_examined": 106, "source_size_bytes": 106,
            "source_mtime_epoch": 1000, "raw_secret": "never export",
            "execution_authorized": True}


class ReadOnlyTests(unittest.TestCase):
    def test_registered_tools_only(self):
        with patch.object(readonly.os, "geteuid", return_value=1234):
            self.assertFalse(readonly.dispatch("get_capabilities", {})["repair_available"])
            for name, args in (("shell", {}), ("observe_snapraid", {"path": "/etc/shadow"}),
                               ("observe_snapraid", {"command": "sync"}), ("observe_root_storage", {"path": "/tmp"}), ("get_capabilities", [])):
                with self.assertRaises(ValueError):
                    readonly.dispatch(name, args)

    def test_root_refusal(self):
        with patch.object(readonly.os, "geteuid", return_value=0):
            with self.assertRaises(ValueError):
                readonly.dispatch("observe_snapraid", {})
            with self.assertRaises(ValueError):
                readonly.dispatch("observe_root_storage", {})

    def test_root_storage_dispatch(self):
        with patch.object(readonly.os, "geteuid", return_value=1234), \
                patch.object(readonly.storage, "observe_current_root", return_value={"observation_state": "source_unavailable"}) as collector:
            self.assertIn("observe_root_storage", readonly.dispatch("get_capabilities", {})["tools"])
            self.assertEqual(readonly.dispatch("observe_root_storage", {})["observation_state"], "source_unavailable")
        collector.assert_called_once_with()

    def test_root_namespace_write_protection_is_not_capacity_pressure(self):
        for percent, inode_percent, original, expected, state in (
            (30, 20, ["read_only"], [], "below_recovery_threshold"),
            (81, 20, ["read_only"], [], "between_thresholds"),
            (85, 20, ["capacity", "read_only"], ["capacity"], "pressure"),
            (30, 85, ["inodes", "read_only"], ["inodes"], "pressure"),
            (90, 90, ["capacity", "inodes", "read_only"], ["capacity", "inodes"], "pressure"),
            (30, 20, [], [], "below_recovery_threshold"),
        ):
            raw = {"observation_state": "capacity_observed", "pressure": original,
                   "pressure_state": "pressure" if original else state,
                   "bytes": {"used_percent": percent}, "inodes": {"used_percent": inode_percent},
                   "preview_recovery_percent": 80, "execution_authorized": False}
            with self.subTest(pressure=original, percent=percent), \
                    patch.object(readonly.storage, "observe_current_root", return_value=raw):
                report = readonly.observe_root_storage()
            self.assertEqual(report["pressure"], expected)
            self.assertEqual(report["pressure_state"], state)
            self.assertIs(report["namespace_read_only"], "read_only" in original)
            self.assertFalse(report["host_root_identity_verified"])
            self.assertFalse(report["host_root_write_state_verified"])
            self.assertFalse(report["execution_authorized"])
            self.assertEqual(raw["pressure"], original)

    def test_root_unavailable_does_not_imply_writable(self):
        with patch.object(readonly.storage, "observe_current_root",
                          return_value={"observation_state": "source_unavailable"}):
            report = readonly.observe_root_storage()
        self.assertIsNone(report["namespace_read_only"])
        self.assertFalse(report["host_root_write_state_verified"])
        self.assertEqual(report["observation_state"], "source_unavailable")

    def test_system_resources_projection(self):
        raw = {"/proc/meminfo": b"MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 200 kB\nSwapFree: 100 kB\nPrivate: secret\n",
               "/proc/loadavg": b"1.25 0.50 0.25 1/100 1234\n",
               "/proc/uptime": b"123.45 234.56\n"}
        with patch.object(readonly.os, "geteuid", return_value=1234), \
                patch.object(readonly.os, "cpu_count", return_value=4), \
                patch.object(readonly.storage, "bounded_read", side_effect=lambda path, limit: raw[path]), \
                patch.object(readonly.time, "time", return_value=1796212343), \
                patch.object(readonly, "sample_cpu_busy", return_value=37):
            report = readonly.dispatch("observe_system_resources", {})
            self.assertIn("observe_system_resources", readonly.capabilities()["tools"])
            with self.assertRaises(ValueError):
                readonly.dispatch("observe_system_resources", {"path": "/etc/shadow"})
        self.assertEqual(report["observation_state"], "resources_observed")
        self.assertEqual(report["cpu_busy_percent"], 37)
        self.assertEqual(report["memory_available_bytes"], 409600)
        self.assertEqual(report["swap_free_bytes"], 102400)
        self.assertEqual(report["load_average"], [1.25, 0.5, 0.25])
        self.assertEqual(report["visible_logical_cpus"], 4)
        self.assertEqual(report["uptime_seconds"], 123)
        self.assertFalse(report["cgroup_limits_verified"])
        self.assertFalse(report["execution_authorized"])
        # The timestamp deliberately contains the synthetic PID digits. Verify the
        # entire allowlisted projection, not a substring of unrelated values.
        self.assertEqual(report, {
            "source": "local_procfs",
            "observation_state": "resources_observed",
            "observed_at_epoch": 1796212343,
            "scope": "visible_procfs",
            "cgroup_limits_verified": False,
            "execution_authorized": False,
            "incident_closure_authorized": False,
            "memory_total_bytes": 1024000,
            "memory_available_bytes": 409600,
            "swap_total_bytes": 204800,
            "swap_free_bytes": 102400,
            "load_average": [1.25, 0.5, 0.25],
            "visible_logical_cpus": 4,
            "uptime_seconds": 123,
            "cpu_busy_percent": 37,
        })

    def test_cpu_sampling_busy_excludes_idle_and_iowait(self):
        with patch.object(readonly, "cpu_counters", side_effect=[
                (100, 0, 100, 100, 100, 0, 0, 0),
                (130, 0, 120, 130, 120, 0, 0, 0)]), patch.object(readonly.time, "sleep"):
            self.assertEqual(readonly.sample_cpu_busy(), 50)
        with patch.object(readonly, "cpu_counters", side_effect=[
                (100, 0, 100, 100, 100, 0, 0, 0),
                (99, 0, 100, 200, 100, 0, 0, 0)]), patch.object(readonly.time, "sleep"):
            with self.assertRaises(ValueError):
                readonly.sample_cpu_busy()

    def test_cpu_projection_only_aggregate_row(self):
        import io
        with patch("builtins.open", return_value=io.BytesIO(
                b"cpu 1 2 3 4 5 6 7 8 9 10\ncpu0 PRIVATE_SENTINEL\n")):
            self.assertEqual(readonly.cpu_counters(), (1, 2, 3, 4, 5, 6, 7, 8))
        with patch("builtins.open", return_value=io.BytesIO(b"cpu 1 2 PRIVATE_SENTINEL\n")):
            with self.assertRaises(ValueError):
                readonly.cpu_counters()

    def test_system_resources_unavailable_or_invalid(self):
        for memory in (b"MemTotal: 1 kB\nMemTotal: 2 kB\n",
                       b"MemTotal: 1 kB\nMemAvailable: 2 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
                       b"MemTotal: 1 MB\n"):
            with patch.object(readonly.storage, "bounded_read", return_value=memory):
                report = readonly.observe_system_resources()
            self.assertEqual(report["observation_state"], "source_unavailable")
            self.assertNotIn("memory_total_bytes", report)
        with patch.object(readonly.storage, "bounded_read", side_effect=PermissionError("private sentinel")):
            report = readonly.observe_system_resources()
        self.assertEqual(report["observation_state"], "source_unavailable")
        self.assertNotIn("private sentinel", str(report))

    def test_actual_procfs_resource_sample(self):
        report = readonly.observe_system_resources()
        self.assertEqual(report["observation_state"], "resources_observed")
        self.assertGreater(report["memory_total_bytes"], 0)
        self.assertGreater(report["visible_logical_cpus"], 0)
        self.assertLessEqual(report["memory_available_bytes"], report["memory_total_bytes"])

    def test_projection_and_no_authority(self):
        with patch.object(readonly.os, "geteuid", return_value=1234), \
                patch.object(readonly.incidents, "observe_aio_file", return_value=fixture()) as collector:
            result = readonly.dispatch("observe_snapraid", {})
        collector.assert_called_once_with()
        self.assertEqual(result["observation_state"], "review_required")
        self.assertEqual(result["last_reported_failure"]["event"], "prior_sync_blocked")
        self.assertNotIn("raw_secret", result)
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["historical_ledger_consulted"])

    def test_invalid_event_and_inconsistent_state_fail_closed(self):
        for changes in ({"last_reported_failure": {"event": "run arbitrary command", "local_time": "2026-01-02 03:45:06"}},
                        {"observation_state": "completion_reported_only"},
                        {"bytes_examined": 999999999}):
            with patch.object(readonly.incidents, "observe_aio_file", return_value={**fixture(), **changes}):
                result = readonly.observe_snapraid()
            self.assertEqual(result["observation_state"], "source_unavailable")
            self.assertNotIn("last_reported_failure", result)
            self.assertFalse(result["execution_authorized"])

    def test_source_unavailable_does_not_leak_error(self):
        with patch.object(readonly.incidents, "observe_aio_file", side_effect=PermissionError("private path")):
            result = readonly.observe_snapraid()
        self.assertEqual(result["observation_state"], "source_unavailable")
        self.assertNotIn("private path", str(result))


if __name__ == "__main__":
    unittest.main()
