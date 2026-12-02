"""Independent optional component policies and guarded lifecycle dispatch."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"awtserver"))
import awtserver_agent_components as c
import awtserver_agent_manage as manage
import contextlib
import io


class ComponentTests(unittest.TestCase):
    def test_preview_and_guard(self):
        for name in c.CATALOG:
            for action in c.ACTIONS:
                self.assertFalse(c.preview(name,action)["production_authorized"])
            with patch.object(c,"guard",side_effect=ValueError("guard")), \
                    patch.object(c.pilot,"lifecycle_lock") as lock:
                with self.assertRaises(ValueError):
                    c.apply(name,"install",confirmed=True)
                lock.assert_not_called()

    def test_strict_model_off_enrollment(self):
        policy={"schema_version":1,"mode":"off","units":[
            {"unit":"app.service","dependency":None,"maintenance":"no"}]}
        self.assertEqual(c.enroll_policy("investigation",policy),policy)
        import awtserver_agent_inference_enrollment_vm as enrollment
        with patch.object(enrollment,"verify",side_effect=ValueError("runtime absent")):
            with self.assertRaises(ValueError):
                c.enroll_policy("investigation",dict(policy,mode="direct"))
        with patch.object(enrollment,"verify",return_value={"direct_enrollment_verified":True}) as verify:
            self.assertEqual(c.enroll_policy("investigation",dict(policy,mode="direct")),dict(policy,mode="direct"))
            verify.assert_called_once_with()
        with self.assertRaises(ValueError):
            c.enroll_policy("history",{"schema_version":1,"service":[],"alerts":[]})

    def test_cli_component_dispatch(self):
        with patch.object(c,"apply",return_value={"completed":True}) as apply, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(manage.developer_main(["install","--component","history"]),0)
            apply.assert_not_called()
            self.assertEqual(manage.developer_main(["disable","--component","history","--apply","--confirm-vm"]),0)
            apply.assert_called_once_with("history","disable",confirmed=True,source=None)

    def test_experimental_component_not_in_public_cli(self):
        with patch.object(c,"apply") as apply, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as rejected:
                manage.main(["install","--component","history"])
            self.assertEqual(rejected.exception.code, 2)
            apply.assert_not_called()


    def test_unit_scope_and_fixed_payloads(self):
        for name in c.CATALOG:
            with patch.object(c.pilot,"trusted_bytes",side_effect=lambda path:path.read_bytes()):
                data=c.payloads(name)
            self.assertEqual(set(data),set(c.spec(name)[1]+c.units(name)))
            self.assertIn(b"PrivateNetwork=yes",data[c.units(name)[0]])
        with patch.object(c.pilot,"trusted_bytes",side_effect=lambda path:path.read_bytes()):
            self.assertIn(b"--confirm-vm",c.payloads("history")[c.units("history")[0]])
        with self.assertRaises(ValueError):
            c.spec("docker")

    def test_mode_switch_off_preserves_selection_and_never_checks_broker(self):
        import json
        import tempfile
        from contextlib import nullcontext
        import awtserver_agent_inference_enrollment_vm as enrollment
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"policy.json"
            old={"schema_version":1,"mode":"direct","units":[
                {"unit":"app.service","dependency":"dep.service","maintenance":"no"}]}
            path.write_bytes(c.encode(old))
            spec=list(c.spec("investigation"))
            spec[4]=path
            with patch.object(c,"guard"),patch.object(c.pilot,"lifecycle_lock",return_value=nullcontext()), \
                    patch.object(c,"installed"),patch.object(c,"stopped"), \
                    patch.object(c,"spec",return_value=tuple(spec)), \
                    patch.object(c,"policy_bytes",side_effect=lambda name:path.read_bytes()), \
                    patch.object(enrollment,"verify",side_effect=ValueError("broker absent")) as verify:
                plan=c.model_mode_plan("off")
                with self.assertRaises(ValueError):
                    c.switch_model_mode("off","0"*64,confirmed=True)
                self.assertEqual(json.loads(path.read_bytes()),old)
                report=c.switch_model_mode("off",plan["expected_policy_sha256"],confirmed=True)
                self.assertTrue(report["selection_preserved"])
                self.assertFalse(report["timer_started"])
                self.assertEqual(json.loads(path.read_bytes()),dict(old,mode="off"))
                verify.assert_not_called()

    def test_mode_switch_direct_refuses_missing_runtime_before_write(self):
        from contextlib import nullcontext
        import awtserver_agent_inference_enrollment_vm as enrollment
        raw=c.encode({"schema_version":1,"mode":"off","units":[
            {"unit":"app.service","dependency":None,"maintenance":"unknown"}]})
        with patch.object(c,"guard"),patch.object(c.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(c,"installed"),patch.object(c,"stopped"), \
                patch.object(c,"policy_bytes",return_value=raw), \
                patch.object(c.os.path,"lexists",return_value=False), \
                patch.object(enrollment,"verify",side_effect=ValueError("broker absent")), \
                patch.object(c.pilot,"create_file") as write:
            with self.assertRaises(ValueError):
                c.switch_model_mode("direct",c.pilot.digest(raw),confirmed=True)
            write.assert_not_called()

    def test_disable_waits_without_stopping_worker(self):
        service,timer=c.units("investigation")
        with patch.object(c,"installed"),patch.object(c.pilot,"run") as run, \
                patch.object(c,"wait_quiet",return_value="failed") as wait:
            self.assertEqual(c.disable("investigation"),"failed")
            run.assert_called_once_with("/usr/bin/systemctl","disable","--now",timer)
            wait.assert_called_once_with("investigation")

    def test_stopped_refuses_queued_job_even_when_inactive(self):
        service,timer=c.units("investigation")
        rows={service:{"ActiveState":"inactive","MainPID":"0"},
              timer:{"ActiveState":"inactive","UnitFileState":"disabled"}}
        with patch.object(c,"loaded",side_effect=rows.__getitem__), \
                patch.object(c,"no_pending_job",side_effect=lambda unit:unit!=service):
            with self.assertRaises(ValueError):
                c.stopped("investigation")

    def test_failed_quiescent_service_not_repaired_or_reset(self):
        service,timer=c.units("investigation")
        rows={service:{"ActiveState":"failed","MainPID":"0"},
              timer:{"ActiveState":"inactive","UnitFileState":"disabled"}}
        with patch.object(c,"loaded",side_effect=rows.__getitem__), \
                patch.object(c,"no_pending_job",return_value=True), \
                patch.object(c.pilot,"run") as run:
            self.assertEqual(c.wait_quiet("investigation"),"failed")
            with self.assertRaises(ValueError):
                c.stopped("investigation")
            run.assert_not_called()

    def test_unmanaged_existing_state_refuses_before_mutation(self):
        with patch.object(c,"absent",side_effect=ValueError("foreign")), \
                patch.object(c,"place_code") as place:
            with self.assertRaises(ValueError):
                c.install("investigation")
            place.assert_not_called()


if __name__ == "__main__":
    unittest.main()
