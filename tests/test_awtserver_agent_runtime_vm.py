"""Offline policy/cleanup tests for the VM-only Docker runtime owner."""
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_runtime_vm as runtime
import awtserver_agent_diagnostics as diag


class RuntimePolicyTests(unittest.TestCase):
    def test_fixed_container_policy_and_deadline(self):
        args = runtime.container_args("direct", "a"*32)
        for flag, value in (("--pull","never"), ("--runtime","runc"), ("--network","none"),
                            ("--cpus","2"), ("--memory","6g"), ("--memory-swap","6g"),
                            ("--user","65532:65532"), ("--cap-drop","ALL"),
                            ("--entrypoint","timeout"), ("--restart","no")):
            self.assertEqual(args[args.index(flag)+1], value)
        self.assertEqual(args[-5:], [runtime.IMAGE, "-k", "5s", "240s", "ollama", "serve"][-5:])
        self.assertIn("type=bind,src="+str(runtime.MODELS)+",dst=/models,readonly", args)
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--publish", args)
        self.assertNotIn("--device", args)
        self.assertIn("540s", runtime.container_args("thinking", "a"*32))

    def test_offline_import_requires_exact_audited_id(self):
        import json
        info = {"Id":runtime.STAGED_IMAGE_ID, "Os":"linux", "Architecture":"amd64",
                "RootFS":{"Layers":["sha256:"+"a"*64]}, "RepoDigests":[]}
        with patch.object(runtime,"docker",return_value=json.dumps([info]).encode()) as docker:
            self.assertEqual(runtime.staged_image(),runtime.STAGED_IMAGE_ID)
            docker.assert_called_once_with("image","inspect",runtime.STAGED_IMAGE_ID)
        for key, bad in (("Id","sha256:"+"b"*64),("Os","windows"),
                         ("Architecture","arm64"),("RootFS",{"Layers":[]})):
            with patch.object(runtime,"docker",return_value=json.dumps([{**info,key:bad}]).encode()):
                with self.assertRaises(ValueError):
                    runtime.staged_image()
        args = runtime.container_args("direct","a"*32,runtime.STAGED_IMAGE_ID)
        self.assertIn(runtime.STAGED_IMAGE_ID,args)
        self.assertNotIn(runtime.IMAGE,args)
        with self.assertRaises(ValueError):
            runtime.container_args("direct","a"*32,"ollama/ollama:latest")

    def test_invalid_mode_and_token(self):
        for mode, token in (("other","a"*32), ("direct","other")):
            with self.assertRaises(ValueError):
                runtime.container_args(mode, token)

    def info(self):
        return {"Image":"sha256:"+"a"*64,
                "Config":{"User":"65532:65532","Entrypoint":["timeout"],"Cmd":["-k","5s","240s","ollama","serve"]},
                "HostConfig":{"NetworkMode":"none","Privileged":False,"Runtime":"runc",
                    "NanoCpus":2_000_000_000,"Memory":runtime.LIMIT,"MemorySwap":runtime.LIMIT,
                    "PidsLimit":256,"PortBindings":{},"CapDrop":["ALL"],"SecurityOpt":["no-new-privileges"],
                    "RestartPolicy":{"Name":"no"}},
                "Mounts":[{"Type":"bind","Source":str(runtime.MODELS),"Destination":"/models","RW":False}]}

    def test_config_verification_rejects_policy_drift(self):
        value = self.info()
        runtime.verify_config(value, value["Image"], "direct")
        for key, changed in (("Privileged",True), ("MemorySwap",runtime.LIMIT*2),
                             ("NetworkMode","bridge"), ("Devices",[{}]), ("PortBindings",{"11434/tcp":[]}),
                             ("NanoCpus",4_000_000_000), ("CapAdd",["SYS_ADMIN"])):
            value = self.info()
            value["HostConfig"][key] = changed
            with self.assertRaises(ValueError):
                runtime.verify_config(value, value["Image"], "direct")
        value = self.info()
        value["Mounts"][0]["RW"] = True
        with self.assertRaises(ValueError):
            runtime.verify_config(value, value["Image"], "direct")

    def test_vm_guard_before_runtime_access(self):
        with patch.object(runtime, "apply_guard", side_effect=ValueError("denied")), \
             patch.object(runtime, "docker") as docker:
            with self.assertRaises(ValueError):
                runtime.investigate("direct", {}, True)
        docker.assert_not_called()

    def test_cleanup_refuses_foreign_container(self):
        with patch.object(runtime, "owned", side_effect=ValueError("identity")), \
             patch.object(runtime, "docker") as docker:
            with self.assertRaises(ValueError):
                runtime.remove_owned("a"*64, "b"*32)
        docker.assert_not_called()

    def test_cleanup_verifies_absence(self):
        with patch.object(runtime, "owned"), patch.object(runtime, "matching_ids", return_value=[]), \
             patch.object(runtime, "docker", side_effect=[b"",b""]) as docker:
            runtime.remove_owned("a"*64, "b"*32)
        self.assertEqual(docker.call_args_list[0].args, ("rm","-f","a"*64))
        self.assertEqual(docker.call_args_list[1].args[0], "ps")

    def test_cleanup_failure_never_reports_success(self):
        with patch.object(runtime, "owned"), patch.object(runtime, "matching_ids", return_value=["a"*64]), \
             patch.object(runtime, "docker", return_value=b""):
            with self.assertRaises(ValueError):
                runtime.remove_owned("a"*64, "b"*32)

    def test_client_enters_network_and_private_mount_namespaces(self):
        command = runtime.client_command(123, "direct")
        self.assertEqual(command[:5], ["/usr/bin/nsenter","--target","123","--net","--"])
        self.assertIn("--propagation", command)
        self.assertIn("private", command)
        self.assertIn("_client", command)

    def test_mount_guard_before_mount(self):
        with patch.object(runtime, "guard"), patch.object(runtime.os, "readlink", return_value="mnt:[1]"), \
             patch.object(runtime, "run") as run:
            with self.assertRaises(ValueError):
                runtime.isolated_client("direct", "mnt:[1]", True)
        run.assert_not_called()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.evidence = dict(health="failed", dependency="unknown", maintenance="no",
            restart="unknown", recent_change="unknown", service_error="unknown",
            unit_result="exit-code", dependency_unit_state="not_configured",
            observed_at_epoch=int(time.time()))
        self.cid = "a"*64
        for name, value in (("guard",None), ("model_directory",None), ("runtime_lock",nullcontext()),
                            ("local_image","sha256:"+"b"*64), ("matching_ids",[]),
                            ("owned",{"State":{"Running":True,"Pid":123}}),
                            ("verify_config",None), ("verify_cgroup",None), ("wait_ready",None),
                            ("remove_owned",None)):
            p = patch.object(runtime,name,return_value=value)
            setattr(self,name,p.start())
            self.addCleanup(p.stop)
        p = patch.object(runtime.worker,"available_ram",return_value=True)
        self.ram = p.start()
        self.addCleanup(p.stop)
        p = patch.object(runtime,"docker",side_effect=[b"2",self.cid.encode(),b"",b""])
        self.docker = p.start()
        self.addCleanup(p.stop)
        p = patch.object(runtime,"run",return_value=b'{"status":"not_started"}')
        self.client = p.start()
        self.addCleanup(p.stop)

    def test_one_shot_cleanup_before_return(self):
        self.assertEqual(runtime.investigate("direct",self.evidence,True),{"status":"not_started"})
        self.remove_owned.assert_called_once()
        self.client.assert_called_once()
        self.assertEqual(self.client.call_args.kwargs["timeout"],150)

    def test_explicit_offline_import_does_not_use_registry_or_fallback(self):
        with patch.object(runtime,"staged_image",return_value=runtime.STAGED_IMAGE_ID) as staged:
            self.assertEqual(runtime.investigate("direct",self.evidence,True,offline_import=True),
                             {"status":"not_started"})
        staged.assert_called_once()
        self.local_image.assert_not_called()
        self.assertIn(runtime.STAGED_IMAGE_ID,self.docker.call_args_list[1].args)
        self.assertNotIn(runtime.IMAGE,self.docker.call_args_list[1].args)

    def test_timeout_still_cleans_exact_container(self):
        self.client.side_effect = subprocess.TimeoutExpired("client",150)
        with self.assertRaises(subprocess.TimeoutExpired):
            runtime.investigate("direct",self.evidence,True)
        self.remove_owned.assert_called_once()
        self.assertEqual(self.remove_owned.call_args.args[0],self.cid)

    def test_cleanup_failure_suppresses_even_valid_reply(self):
        self.remove_owned.side_effect = ValueError("cleanup")
        with self.assertRaises(ValueError):
            runtime.investigate("direct",self.evidence,True)

    def test_existing_container_preserved(self):
        self.matching_ids.return_value = [self.cid]
        with self.assertRaises(ValueError):
            runtime.investigate("direct",self.evidence,True)
        self.remove_owned.assert_not_called()
        self.client.assert_not_called()
        self.assertEqual(self.docker.call_count,1)

    def test_low_memory_skips_all_docker_calls(self):
        self.ram.return_value = False
        self.assertEqual(runtime.investigate("direct",self.evidence,True),{"status":"not_started"})
        self.docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
