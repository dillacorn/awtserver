import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_docker_observer as observer
import awtserver_agent_docker_status_vm as collector

ROW = dict(name="example", state="running", health="healthy", exit_code=0,
           restart_count=0, oom_killed=False, compose_project=None, compose_service=None)
SNAPSHOT = dict(schema_version=1, captured_at_epoch=1000, containers=[ROW])


class ObserverTests(unittest.TestCase):
    def test_refusal_before_sampling(self):
        for confirmed, uid, host in ((False, 0, "openmediavault"),
                                     (True, 1234, "openmediavault"),
                                     (True, 0, "awtserver-agent-test")):
            with patch.object(observer.os, "geteuid", return_value=uid), \
                    patch.object(observer, "omv_present", return_value=host=="openmediavault"), \
                    patch.object(observer.platform, "machine", return_value="x86_64"), \
                    patch.object(collector, "collect_snapshot") as sample:
                with self.assertRaises(ValueError):
                    observer.collect(confirmed)
                sample.assert_not_called()

    def test_guard_requires_exact_platform_and_install(self):
        with patch.object(observer.os, "geteuid", return_value=0), \
                patch.object(observer, "omv_present", return_value=True), \
                patch.object(observer.platform, "machine", return_value="x86_64"), \
                patch.object(observer, "parse_os_release", return_value={"ID": "debian", "VERSION_ID": "13"}):
            with self.assertRaises(ValueError):
                observer.guard(True)
        with patch.object(observer.os, "geteuid", return_value=0), \
                patch.object(observer, "omv_present", return_value=True), \
                patch.object(observer.platform, "machine", return_value="x86_64"), \
                patch.object(observer, "parse_os_release", return_value={"ID": "debian", "VERSION_ID": "12"}), \
                patch.object(observer, "CODE", Path("/tmp/untrusted")):
            with self.assertRaises(ValueError):
                observer.guard(True)

    def test_approved_group_only(self):
        with patch.object(observer, "guard", return_value=985), \
                patch.object(collector, "publish") as publish, \
                patch.object(collector, "collect_snapshot",
                             side_effect=lambda callback: callback(SNAPSHOT, ("example",))):
            observer.collect(True)
        publish.assert_called_once_with(SNAPSHOT, ("example",), reader_gid=985)

    def test_optional_export_failure_preserves_original_observation(self):
        with patch.object(observer, "guard", return_value=985), \
                patch.object(collector, "publish") as publish, \
                patch.object(observer, "publish_notification_input", side_effect=ValueError("PRIVATE_SENTINEL")), \
                patch.object(collector, "collect_snapshot",
                             side_effect=lambda callback: (callback(SNAPSHOT, ("example",)), SNAPSHOT)[1]), \
                patch.object(observer.sys, "stderr") as stderr:
            self.assertEqual(observer.collect(True), SNAPSHOT)
            self.assertNotIn("PRIVATE_SENTINEL", repr(stderr.write.call_args_list))
        publish.assert_called_once_with(SNAPSHOT, ("example",), reader_gid=985)

    def test_independent_notification_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            account = SimpleNamespace(pw_name="awtserver-notify", pw_uid=1234, pw_gid=1235,
                                      pw_dir="/nonexistent", pw_shell="/usr/sbin/nologin")
            group = SimpleNamespace(gr_gid=1235, gr_mem=[])
            with patch.object(observer, "NOTIFY_INPUT", directory), \
                    patch.object(observer.pwd, "getpwnam", return_value=account), \
                    patch.object(observer.grp, "getgrnam", return_value=group), \
                    patch.object(observer.pwd, "getpwall", return_value=[account]), \
                    patch.object(observer.os, "getgrouplist", return_value=[1235]), \
                    patch.object(observer, "require_directory") as require, \
                    patch.object(collector, "publish") as publish:
                observer.publish_notification_input(SNAPSHOT, ("example",))
                require.assert_called_once_with(directory, 1235, 0o750)
                publish.assert_called_once_with(SNAPSHOT, ("example",), reader_gid=1235,
                                                destination=directory / "docker.json")
                (directory / "foreign").touch()
                with self.assertRaises(ValueError):
                    observer.publish_notification_input(SNAPSHOT, ("example",))
                publish.assert_called_once()

    def test_group_publication_and_foreign_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "docker.json"
            with patch.object(collector, "DIRECTORY", directory), \
                    patch.object(collector.status, "SNAPSHOT", target), \
                    patch.object(collector, "read_selection", return_value=("example",)), \
                    patch.object(collector.os, "fchown") as chown:
                collector.publish(SNAPSHOT, ("example",), reader_gid=985)
                chown.assert_called_once()
                self.assertEqual(chown.call_args.args[1:], (0, 985))
                self.assertEqual(target.stat().st_mode & 0o777, 0o640)
                self.assertEqual(json.loads(target.read_text()), SNAPSHOT)
                target.chmod(0o644)
                with self.assertRaises(ValueError):
                    collector.publish(SNAPSHOT, ("example",), reader_gid=985)
                self.assertEqual(json.loads(target.read_text()), SNAPSHOT)
                self.assertEqual(list(directory.iterdir()), [target])


if __name__ == "__main__":
    unittest.main()
