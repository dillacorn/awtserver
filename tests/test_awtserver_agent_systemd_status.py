"""Operator-selected, unprivileged systemd observation contract."""
import sys
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_readonly as readonly
import awtserver_agent_systemd_status as status


def selection(*units):
    return {"schema_version": 1, "units": list(units)}


def unit_row(unit, state="active", result="success"):
    return dict(Id=unit, ActiveState=state, Result=result, LoadState="loaded",
                SubState="running", StateChangeTimestampMonotonic="1",
                InvocationID="a" * 32)


class SystemdStatusTests(unittest.TestCase):
    def setUp(self):
        uid = patch.object(status.os, "geteuid", return_value=65534)
        uid.start()
        self.addCleanup(uid.stop)

    def test_selection_validation(self):
        self.assertEqual(status.validate_selection(selection("example.service")), ("example.service",))
        for value in (selection(), selection("x.service", "x.service"),
                      selection("--all"), selection("*.service"), selection("x/y.service"),
                      selection("x@.service"), selection(*[f"x{i}.service" for i in range(9)]),
                      {"schema_version": True, "units": ["x.service"]},
                      {**selection("x.service"), "command": "restart"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                status.validate_selection(value)

    def test_no_selection_no_query(self):
        with patch.object(status, "read_selection", side_effect=OSError("secret")), \
                patch.object(status.services, "read_unit") as read:
            report = status.observe_status()
        read.assert_not_called()
        self.assertEqual(report["observation_state"], "source_unavailable")
        self.assertNotIn("secret", str(report))

    def test_active_and_failed_only_observation(self):
        names = ("a.service", "b.service")
        a, b = unit_row(names[0]), unit_row(names[1], "failed", "oom-kill")
        with patch.object(status, "read_selection", return_value=names), \
                patch.object(status.services, "read_unit", side_effect=[a, a, b, b]) as read:
            report = status.observe_status()
        self.assertEqual([call.args[0] for call in read.call_args_list], [names[0]] * 2 + [names[1]] * 2)
        self.assertEqual(report["observation_state"], "review_required")
        self.assertEqual(report["review_count"], 1)
        self.assertTrue(report["coverage_complete"])
        self.assertEqual(report["units"][1]["result"], "oom-kill")
        self.assertNotIn("InvocationID", str(report))
        for flag in ("application_health_verified", "execution_authorized",
                     "intentional_stop_verified", "incident_closure_authorized"):
            self.assertFalse(report[flag])

    def test_partial_coverage_not_healthy(self):
        names = ("a.service", "b.service")
        a = unit_row(names[0])
        for failure in (OSError("private"), subprocess.TimeoutExpired("systemctl", 5)):
            with patch.object(status, "read_selection", return_value=names), \
                    patch.object(status.services, "read_unit", side_effect=[a, a, failure]):
                report = status.observe_status()
            self.assertEqual(report["observation_state"], "inconclusive")
            self.assertFalse(report["coverage_complete"])
            self.assertEqual(report["observed_count"], 1)
            self.assertEqual(report["units"][1]["state"], "unknown")

    def test_changed_sample_and_selection(self):
        a = unit_row("a.service")
        with patch.object(status, "read_selection", return_value=("a.service",)), \
                patch.object(status.services, "read_unit", side_effect=[a, {**a, "InvocationID": "b"*32}]):
            self.assertEqual(status.observe_status()["observation_state"], "source_unavailable")
        with patch.object(status, "read_selection", side_effect=[("a.service",), ("b.service",)]), \
                patch.object(status.services, "read_unit", return_value=a):
            report = status.observe_status()
        self.assertNotIn("units", report)

    def test_deadline_and_root_refusal(self):
        with patch.object(status.time, "monotonic", return_value=100), \
                patch.object(status.services, "read_unit") as read:
            self.assertEqual(status.sample("a.service", 100)["state"], "unknown")
            read.assert_not_called()
        with patch.object(status.os, "geteuid", return_value=0), \
                patch.object(status, "read_selection") as config:
            with self.assertRaises(ValueError):
                status.observe_status()
            config.assert_not_called()

    def test_remote_cannot_choose_units(self):
        with patch.object(status, "read_selection", side_effect=OSError):
            self.assertIn("observe_systemd_status", readonly.dispatch("get_capabilities", {})["tools"])
            self.assertEqual(readonly.dispatch("observe_systemd_status", {})["observation_state"],
                             "source_unavailable")
        with self.assertRaises(ValueError):
            readonly.dispatch("observe_systemd_status", {"unit": "other.service"})

    def test_timeout_override_cannot_exceed_bound(self):
        for timeout in (6, 0, -1, True, float("nan"), float("inf")):
            with patch.object(status.services.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    status.services.read_unit("a.service", timeout=timeout)
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

