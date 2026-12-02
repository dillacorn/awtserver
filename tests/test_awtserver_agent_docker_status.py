import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_docker_status as status
import awtserver_agent_docker_status_vm as producer
import awtserver_agent_readonly as readonly

ROW = dict(name="example", state="running", health="healthy", exit_code=0,
           restart_count=0, oom_killed=False, compose_project=None,
           compose_service=None)


def snapshot(*rows, stamp=1000):
    return dict(schema_version=1, captured_at_epoch=stamp, containers=list(rows))


class DockerStatusTests(unittest.TestCase):
    def test_snapshot_health_not_application_health(self):
        for rows, expected, count in (
                ([ROW], "status_reported_only", 0),
                ([{**ROW, "state": "exited", "health": "none"}], "review_required", 1),
                ([{**ROW, "health": "unhealthy"}], "review_required", 1),
                ([{**ROW, "oom_killed": True}], "review_required", 1),
                ([{**ROW, "health": "starting"}], "review_required", 1),
                ([], "status_reported_only", 0)):
            with self.subTest(rows=rows), patch.object(status, "read_snapshot", return_value=snapshot(*rows)), \
                    patch.object(status.time, "time", return_value=1001):
                result = status.observe_status()
            self.assertEqual(result["observation_state"], expected)
            self.assertEqual(result["review_count"], count)
            for key in ("live_state_verified", "application_health_verified", "intentional_stop_verified",
                        "execution_authorized", "incident_closure_authorized"):
                self.assertIs(result[key], False)

    def test_invalid_rows_and_duplicates(self):
        for rows in ([{**ROW, "name": "bad\nname"}], [{**ROW, "state": "unknown"}],
                     [{**ROW, "health": []}], [{**ROW, "restart_count": True}],
                     [{**ROW, "env": "secret"}], [{**ROW, "compose_project": "/private"}],
                     [ROW, ROW], [ROW] * (status.MAX_CONTAINERS + 1)):
            with self.subTest(rows=rows[:2]), self.assertRaises(ValueError):
                status.validate_snapshot(snapshot(*rows))

    def test_stale_future_and_unavailable(self):
        for now, expected in ((1000, "status_reported_only"), (1301, "stale"),
                              (999, "source_unavailable")):
            with patch.object(status, "read_snapshot", return_value=snapshot(ROW)), \
                    patch.object(status.time, "time", return_value=now):
                result = status.observe_status()
            self.assertEqual(result["observation_state"], expected)
            if expected == "source_unavailable":
                self.assertNotIn("containers", result)
        with patch.object(status, "read_snapshot", side_effect=OSError("secret path")):
            self.assertNotIn("secret path", str(status.observe_status()))

    def test_mcp_no_arguments_or_root(self):
        with patch.object(readonly.os, "geteuid", return_value=1234), \
                patch.object(status, "read_snapshot", side_effect=OSError):
            self.assertIn("observe_docker_status", readonly.dispatch("get_capabilities", {})["tools"])
            self.assertEqual(readonly.dispatch("observe_docker_status", {})["observation_state"], "source_unavailable")
            with self.assertRaises(ValueError):
                readonly.dispatch("observe_docker_status", {"path": "/tmp"})
        with patch.object(readonly.os, "geteuid", return_value=0):
            with self.assertRaises(ValueError):
                readonly.dispatch("observe_docker_status", {})

    def test_guard_before_collection(self):
        with patch.object(producer, "apply_guard", side_effect=ValueError("blocked")), \
                patch.object(producer, "endpoint") as endpoint:
            with self.assertRaises(ValueError):
                producer.collect(True)
            endpoint.assert_not_called()

    def test_selection_requires_exact_reviewed_names(self):
        for value in (
            {"schema_version": 1, "containers": []},
            {"schema_version": 1, "containers": ["example", "example"]},
            {"schema_version": 1, "containers": ["--all"]},
            {"schema_version": 1, "containers": ["/private/path"]},
            {"schema_version": 1, "containers": ["example"], "token": "private-sentinel"},
            {"schema_version": True, "containers": ["example"]},
        ):
            with self.assertRaises(ValueError):
                producer.validate_selection(value)
        self.assertEqual(producer.validate_selection(
            {"schema_version": 1, "containers": ["second", "example"]}),
            ("example", "second"))
        with patch.object(producer.status.native, "read_snapshot_data",
                          side_effect=PermissionError("private-sentinel")), \
                patch.object(producer, "guard"), \
                tempfile.TemporaryDirectory() as tmp, \
                patch.object(producer, "PRIVATE", Path(tmp)), \
                patch.object(producer, "endpoint") as endpoint:
            with self.assertRaises(PermissionError):
                producer.collect(True)
            endpoint.assert_not_called()

    def test_template_handles_absent_health_key(self):
        # Exact expression accepted by real Docker 26.1.5 on both running
        # unhealthy and never-started containers in the disposable VM.
        self.assertIn('{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}}',
                      producer.FORMAT)
        self.assertNotIn(".State.Health", producer.FORMAT)
        cid = "a" * 64
        row = [cid, "/example", "created", None, 0, 0, False]
        with patch.object(producer.inventory, "inspect_rows", return_value=[row]):
            self.assertEqual(producer.sample(10, ("example",)),
                             {cid: {**ROW, "state": "created", "health": "none"}})

    def test_sample_exact_projected_fields(self):
        cid = "a" * 64
        row = [cid, "/example", "running", "healthy", 0, 0, False]
        with patch.object(producer.inventory, "docker") as docker, \
                patch.object(producer.inventory, "inspect_rows", return_value=[row]) as inspect:
            self.assertEqual(producer.sample(10, ("example",)), {cid: ROW})
        docker.assert_not_called()
        inspect.assert_called_once_with("container", ["example"], producer.FORMAT, 10, config=producer.CONFIG)
        for forbidden in (".Config", ".Mounts", ".State.Health.Log", ".State.Error", ".LogPath"):
            self.assertNotIn(forbidden, producer.FORMAT)
        # Even syntactically valid identifiers must not bypass local enrollment.
        for rows in ([], [row, row], [[cid, "/private-sentinel", *row[2:]]],
                     [[cid, "/example", *row[2:], "private-sentinel"]],
                     [["not-a-container-id", *row[1:]]],
                     [[cid, "/example", "private-sentinel", *row[3:]]]):
            with patch.object(producer.inventory, "inspect_rows", return_value=rows):
                with self.assertRaises(ValueError) as error:
                    producer.sample(10, ("example",))
                self.assertNotIn("private-sentinel", str(error.exception))

    def test_selected_snapshot_rejects_extra_names_and_labels(self):
        for row in ({**ROW, "name": "private-sentinel"},
                    {**ROW, "compose_project": "private-sentinel"},
                    {**ROW, "compose_service": "private-sentinel"}):
            with self.assertRaises(ValueError) as error:
                producer.selected_snapshot(snapshot(row), ("example",))
            self.assertNotIn("private-sentinel", str(error.exception))

    def test_selection_change_never_publishes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(producer, "PRIVATE", Path(tmp)), \
                patch.object(producer, "guard"), \
                patch.object(producer, "read_selection", side_effect=[("example",), ("other",)]), \
                patch.object(producer, "endpoint", return_value=(1, 2, 3, "daemon")), \
                patch.object(producer, "sample", return_value={"a": ROW}), \
                patch.object(producer, "publish") as publish:
            with self.assertRaises(ValueError):
                producer.collect(True)
            publish.assert_not_called()

    def test_changed_sample_never_publishes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(producer, "PRIVATE", Path(tmp)), \
                patch.object(producer, "guard"), patch.object(producer, "read_selection", return_value=("example",)), \
                patch.object(producer, "endpoint", return_value=(1, 2, 3, "daemon")), \
                patch.object(producer, "sample", side_effect=[{"a": ROW}, {}]), \
                patch.object(producer, "publish") as publish:
            with self.assertRaises(ValueError):
                producer.collect(True)
            publish.assert_not_called()

    def test_publication_preserves_foreign_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "docker.json"
            with patch.object(producer, "DIRECTORY", directory), patch.object(status, "SNAPSHOT", target), \
                    patch.object(producer, "read_selection", return_value=("example",)):
                producer.publish(snapshot(ROW), ("example",))
                self.assertEqual(json.loads(target.read_text()), snapshot(ROW))
                self.assertEqual(target.stat().st_mode & 0o777, 0o644)
                with patch.object(status, "read_snapshot", side_effect=ValueError("foreign")):
                    with self.assertRaises(ValueError):
                        producer.publish(snapshot(ROW, stamp=1001), ("example",))
                self.assertEqual(json.loads(target.read_text()), snapshot(ROW))
                self.assertEqual(list(directory.iterdir()), [target])
                for row in ({**ROW, "compose_project": "private-sentinel"},
                            {**ROW, "name": "private-sentinel"}):
                    with self.assertRaises(ValueError):
                        producer.publish(snapshot(row, stamp=1001), ("example",))
                self.assertNotIn("private-sentinel", target.read_text())
                self.assertEqual(json.loads(target.read_text()), snapshot(ROW))


if __name__ == "__main__":
    unittest.main()
