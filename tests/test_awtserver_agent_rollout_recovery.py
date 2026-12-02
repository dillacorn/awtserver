"""Filesystem-backed interrupted rollout tests, entirely synthetic.

Only private temporary directories are mutated. Systemd, identity lookup
and the root-only trust checks are replaced by explicit fixture boundaries.
Actual program bytes, rename operations and durable checkpoint writes
are exercised. No host service or credential access.
"""
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, call

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"awtserver"))
import awtserver_agent_notification_rollout as r


class RecoveryFilesystemTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.stage=self.base/"stage"
        self.stage.mkdir(mode=0o700)
        self.units=self.base/"units"
        self.units.mkdir()
        self.live=self.base/"observer"
        self.sender=self.base/"sender"
        self.sender.mkdir(mode=0o755)
        (self.sender/"sender.py").write_bytes(b"# synthetic sender\n")
        self.previous=r.side(self.live,".rollout-original")
        self.next=r.side(self.live,".rollout-next")
        self.retained=r.side(self.live,".rollout-candidate")
        self.digest="a"*64
        self.original=b"# original observer\n"
        self.candidate=b"# candidate observer\n"
        self.data={"observer/observer.py":self.candidate}
        pins={"observer":{"observer.py":r.blob(self.original)},
              "sender":{"sender.py":r.blob(b"# synthetic sender\n")},"units":{}}
        for unit in r.OBSERVER_UNITS:
            raw=("# synthetic "+unit+"\n").encode()
            (self.units/unit).write_bytes(raw)
            pins["units"][unit]=r.blob(raw)
        for obj,name,value in ((r,"STAGE",self.stage),(r,"UNIT_DIR",self.units),
                                (r.observer,"INSTALL",self.live),(r.sender,"INSTALL",self.sender),
                                (r,"PINS",pins)):
            self.stack.enter_context(patch.object(obj,name,value))
        self.stack.enter_context(patch.object(r.pilot,"lifecycle_lock",return_value=nullcontext()))
        self.stack.enter_context(patch.object(r.pilot,"trusted_bytes",side_effect=self.read))
        self.stack.enter_context(patch.object(r.identities,"exact_directory",side_effect=self.directory))
        self.ctl=self.stack.enter_context(patch.object(r,"ctl"))
        self.stack.enter_context(patch.object(r,"stopped_timer"))
        self.wait=self.stack.enter_context(patch.object(r,"wait_idle"))
        self.stack.enter_context(patch.object(r,"checked_unit",side_effect=self.unit))
        self.review=self.stack.enter_context(patch.object(r,"early_review",side_effect=self.layout))

    def read(self,path):
        self.assertTrue(path.is_relative_to(self.base))
        if path.is_symlink() or not path.is_file():
            raise ValueError("Untrusted synthetic file")
        return path.read_bytes()

    def directory(self,path,uid,gid,mode):
        self.assertTrue(path.is_relative_to(self.base))
        if path.is_symlink() or not path.is_dir() or path.stat().st_mode&0o777!=mode:
            raise ValueError("Untrusted synthetic directory")

    def unit(self,unit,raw):
        self.assertIn(unit,r.OBSERVER_UNITS)
        self.assertEqual(self.read(self.units/unit),raw)
        if unit.endswith(".timer"):
            return {"ActiveState":"active","UnitFileState":"enabled"}
        return {"Result":"success","ExecMainStatus":"0"}

    def put(self,path,raw):
        path.mkdir(mode=0o700)
        path.chmod(0o700)
        (path/"observer.py").write_bytes(raw)

    def layout(self,digest):
        self.assertEqual(digest,self.digest)
        view={key:r.inventory_state(path,"observer",self.data,0o700)
              for key,path in (("live",self.live),("original",self.previous),
                               ("next",self.next),("retained",self.retained))}
        if view["retained"]!="absent" or not r.recoverable_layout(view["live"],view["original"],view["next"]):
            raise ValueError("Unrecognized layout")
        return {},self.data,{"observer":view,"sender":{"live":"original"}}

    def assert_restored(self):
        result=r.recover_early_observer(self.digest)
        self.assertTrue(result["observer_restored"])
        self.assertFalse(result["sender_modified"])
        self.assertFalse(result["notification_timer_enabled"])
        self.assertEqual((self.live/"observer.py").read_bytes(),self.original)
        self.assertEqual((self.sender/"sender.py").read_bytes(),b"# synthetic sender\n")
        r.require_marker(r.EARLY_RESTORED,self.digest)
        r.require_marker(r.EARLY_VERIFIED,self.digest)
        self.assertEqual(self.ctl.call_args_list,[
            call("stop","--",r.OBSERVER_UNITS[1]),
            call("start","--",r.OBSERVER_UNITS[0]),
            call("start","--",r.OBSERVER_UNITS[1])])

    def test_original_missing_after_first_rename(self):
        self.put(self.previous,self.original)
        self.put(self.next,self.candidate)
        self.assert_restored()
        self.assertEqual((self.next/"observer.py").read_bytes(),self.candidate)
        self.assertFalse(self.previous.exists())

    def test_candidate_installed_before_unit_replacement(self):
        self.put(self.previous,self.original)
        self.put(self.live,self.candidate)
        self.assert_restored()
        self.assertEqual((self.retained/"observer.py").read_bytes(),self.candidate)
        self.assertFalse(self.previous.exists())

    def test_original_still_live_preserves_staged_candidate(self):
        self.put(self.live,self.original)
        self.put(self.next,self.candidate)
        inode=self.live.stat().st_ino
        self.assert_restored()
        self.assertEqual(self.live.stat().st_ino,inode)
        self.assertEqual((self.next/"observer.py").read_bytes(),self.candidate)

    def test_foreign_candidate_refuses_before_any_changes(self):
        self.put(self.previous,self.original)
        self.put(self.live,b"# unknown\n")
        with self.assertRaises(ValueError):
            r.recover_early_observer(self.digest)
        self.ctl.assert_not_called()
        self.assertFalse((self.stage/r.EARLY_RESTORED).exists())
        self.assertEqual((self.live/"observer.py").read_bytes(),b"# unknown\n")

    def test_failed_observer_smoke_is_not_a_verified_recovery(self):
        self.put(self.previous,self.original)
        self.put(self.live,self.candidate)
        with patch.object(r,"checked_unit",return_value={"Result":"exit-code","ExecMainStatus":"1"}):
            with self.assertRaises(ValueError):
                r.recover_early_observer(self.digest)
        self.assertEqual((self.live/"observer.py").read_bytes(),self.original)
        self.assertEqual((self.retained/"observer.py").read_bytes(),self.candidate)
        r.require_marker(r.EARLY_RESTORED,self.digest)
        self.assertFalse((self.stage/r.EARLY_VERIFIED).exists())
        self.assertEqual(self.ctl.call_args_list,[
            call("stop","--",r.OBSERVER_UNITS[1]),
            call("start","--",r.OBSERVER_UNITS[0])])

    def test_changed_layout_after_quiescence_preserves_original(self):
        self.put(self.previous,self.original)
        self.put(self.live,self.candidate)
        self.wait.side_effect=lambda *args,**kwargs:(self.live/"observer.py").write_bytes(b"# changed\n")
        with self.assertRaises(ValueError):
            r.recover_early_observer(self.digest)
        self.assertEqual((self.previous/"observer.py").read_bytes(),self.original)
        self.assertEqual((self.live/"observer.py").read_bytes(),b"# changed\n")
        self.assertFalse(self.retained.exists())
        r.require_marker(r.EARLY_RESTORED,self.digest)
        self.assertFalse((self.stage/r.EARLY_VERIFIED).exists())
        self.ctl.assert_called_once_with("stop","--",r.OBSERVER_UNITS[1])


if __name__=="__main__":
    unittest.main()
