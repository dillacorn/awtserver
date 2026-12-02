"""Scoped rollout review/staging; never contacts Docker or notification endpoint."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"awtserver"))
import awtserver_agent_notification_rollout as r


class RolloutTests(unittest.TestCase):
    def snapshot(self, stamp=1000):
        def row(name,state):
            return dict(name=name,state=state,health="none",exit_code=0,restart_count=0,
                        oom_killed=False,compose_project=None,compose_service=None)
        return dict(schema_version=1,captured_at_epoch=stamp,
                    containers=[row("app","running"),row("init","exited")])

    def test_explicit_expected_running_and_no_other_sources(self):
        policy=r.source_policy(self.snapshot(),("app","init"),["init"],1001)
        self.assertEqual(policy["docker"]["expected_running"],["app"])
        self.assertTrue(policy["root"])
        self.assertTrue(policy["resources"])
        self.assertEqual(policy["schema_version"], 2)
        self.assertFalse(policy["aio"])
        self.assertFalse(policy["systemd"])
        for excluded in ([],["app"],["init","init"],["missing"]):
            with self.assertRaises(ValueError):
                r.source_policy(self.snapshot(),("app","init"),excluded,1001)

    def test_stale_future_unknown_or_unapproved_snapshot_refused(self):
        for value,now in ((self.snapshot(),1301),(self.snapshot(),999),
                          (self.snapshot()|{"private":"sentinel"},1001)):
            with self.assertRaises(ValueError):
                r.source_policy(value,("app","init"),["init"],now)
        with self.assertRaises(ValueError):
            r.source_policy(self.snapshot(),("app",),[],1001)

    def test_pinned_exact_inventories_and_compiled_candidate(self):
        self.assertEqual(set(r.PINS["sender"]),set(r.sender.MODULES))
        self.assertEqual(set(r.PINS["observer"]),set(r.observer.MODULES))
        with patch.object(r.pilot,"trusted_bytes",side_effect=lambda p:p.read_bytes()):
            data=r.candidate()
        self.assertEqual(len(data),len(r.sender.MODULES)+len(r.observer.MODULES)+4)
        self.assertEqual(r.blob(data["units/"+r.OBSERVER_UNITS[1]]),r.PINS["units"][r.OBSERVER_UNITS[1]])

    def test_guard_before_any_review_or_stage(self):
        with patch.object(r,"guard",side_effect=ValueError("guard")), \
                patch.object(r,"review") as review,patch.object(r,"stage") as stage:
            self.assertEqual(r.main(["review","--confirm-observation"]),1)
            review.assert_not_called()
            stage.assert_not_called()

    def test_live_confirmation_separate_from_observation(self):
        with patch.object(r,"guard") as guard, patch.object(r,"cutover") as cutover:
            with self.assertRaises(SystemExit):
                r.main(["cutover","--confirm-observation","--plan-digest","a"*64])
            guard.assert_not_called()
            cutover.assert_not_called()

    def test_confirmed_dispatch_and_readonly_confirmation_refusal(self):
        import io
        from contextlib import redirect_stdout
        digest="a"*64
        cases=(("cutover","cutover",(["init"],digest)),
               ("complete-cutover","complete_cutover",(digest,)),
               ("activate","activate",(digest,)),
               ("pause","pause",(digest,)),
               ("restore-observer","restore_observer",(digest,)),
               ("recover-early-observer","recover_early_observer",(digest,)))
        for action,method,expected in cases:
            with self.subTest(action=action),patch.object(r,"guard") as guard, \
                    patch.object(r,method,return_value={"fixture":True}) as apply, \
                    redirect_stdout(io.StringIO()):
                args=[action,"--confirm-observation","--confirm-live-change","--plan-digest",digest]
                if action=="cutover":
                    args.extend(("--exclude-stopped","init"))
                self.assertEqual(r.main(args),0)
                guard.assert_called_once_with(True)
                apply.assert_called_once_with(*expected)
        with patch.object(r,"guard") as guard:
            for action in ("review","stage","recovery-review"):
                args=[action,"--confirm-observation","--confirm-live-change"]
                if action!="review":
                    args.extend(("--plan-digest",digest))
                with self.assertRaises(SystemExit):
                    r.main(args)
            guard.assert_not_called()

    def test_activation_cannot_bypass_completed_cutover(self):
        from contextlib import nullcontext
        with patch.object(r.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(r,"staged_plan",return_value=({"plan_sha256":"a"*64},{})), \
                patch.object(r,"require_marker",side_effect=ValueError("missing")), \
                patch.object(r,"ctl") as ctl:
            with self.assertRaises(ValueError):
                r.activate("a"*64)
            ctl.assert_not_called()

    def test_pause_does_not_stop_running_sender(self):
        data={"units/"+u:b"unit" for u in r.NEW_UNITS}
        with patch.object(r,"checked_unit"),patch.object(r,"stopped_timer"), \
                patch.object(r,"wait_idle") as wait,patch.object(r,"ctl") as ctl:
            r.pause_verified(data)
            ctl.assert_called_once_with("disable","--now","--",r.NEW_UNITS[1])
            wait.assert_called_once_with(r.NEW_UNITS[0],b"unit",100,allow_failed=True)

    def test_quiescence_requires_exact_no_job_property(self):
        with patch.object(r.pilot,"run") as command:
            command.return_value='(uo) 0 "/"\n'
            self.assertTrue(r.no_pending_job(r.NEW_UNITS[0]))
            command.return_value='(uo) 42 "/org/freedesktop/systemd1/job/42"\n'
            self.assertFalse(r.no_pending_job(r.NEW_UNITS[0]))
            with self.assertRaises(ValueError):
                r.no_pending_job("unrelated.service")

    def test_pause_accepts_quiescent_failed_sender_without_clearing_failure(self):
        row={"ActiveState":"failed","MainPID":"0"}
        with patch.object(r,"checked_unit",return_value=row), \
                patch.object(r,"no_pending_job",return_value=True), \
                patch.object(r,"ctl") as ctl:
            r.wait_idle(r.NEW_UNITS[0],b"unit",1,allow_failed=True)
            ctl.assert_not_called()

    def test_resume_requires_verified_prior_activation(self):
        from contextlib import nullcontext
        with patch.object(r.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(r,"staged_plan",return_value=({"plan_sha256":"a"*64},{})), \
                patch.object(r.os.path,"lexists",return_value=False), \
                patch.object(r,"require_marker",side_effect=[None,None,ValueError("not verified")]), \
                patch.object(r,"ctl") as ctl:
            with self.assertRaises(ValueError):
                r.activate("a"*64,resume=True)
            ctl.assert_not_called()

    def test_changed_fresh_review_refuses_before_cutover_marker(self):
        from contextlib import nullcontext
        with patch.object(r.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(r,"staged_plan",return_value=({"plan_sha256":"a"*64},{})), \
                patch.object(r.os.path,"lexists",return_value=False), \
                patch.object(r,"review",return_value=({"plan_sha256":"b"*64},{})), \
                patch.object(r,"marker") as marker,patch.object(r,"ctl") as ctl:
            with self.assertRaises(ValueError):
                r.cutover([],"a"*64)
            marker.assert_not_called()
            ctl.assert_not_called()

    def test_recovery_layout_exact_allowed_states(self):
        import itertools
        states=("absent","original","candidate","unverified")
        accepted={("original","absent","absent"),("original","absent","candidate"),
                  ("absent","original","absent"),("absent","original","candidate"),
                  ("candidate","original","absent")}
        self.assertEqual({row for row in itertools.product(states,repeat=3)
                          if r.recoverable_layout(*row)},accepted)

    def test_recovery_refusal_precedes_any_service_action(self):
        from contextlib import nullcontext
        with patch.object(r.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(r,"early_review",side_effect=ValueError("foreign")), \
                patch.object(r,"marker") as marker,patch.object(r,"ctl") as ctl:
            with self.assertRaises(ValueError):
                r.recover_early_observer("a"*64)
            marker.assert_not_called()
            ctl.assert_not_called()

    def test_recovery_review_is_read_only(self):
        layout={"observer":{"live":"original"},"sender":{"live":"absent"}}
        with patch.object(r,"early_review",return_value=({}, {},layout)), \
                patch.object(r,"ctl") as ctl,patch.object(r,"marker") as marker:
            result=r.recovery_review("a"*64)
            self.assertEqual(result["program_layout"],layout)
            self.assertFalse(result["sender_recovery_supported"])
            self.assertFalse(result["execution_authorized"])
            ctl.assert_not_called()
            marker.assert_not_called()

    def test_sender_input_probe_uses_docker_bound_and_schema(self):
        import io
        import json
        from contextlib import redirect_stdout
        snapshot=self.snapshot()
        template=snapshot["containers"][0]
        snapshot["containers"]=[dict(template,name=f"app-{i}") for i in range(65)]
        self.assertGreater(len(json.dumps(snapshot)),r.native.MAX_SNAPSHOT)
        self.assertLess(len(json.dumps(snapshot)),r.docker.MAX_BYTES)

        def read(path, *, limit=r.native.MAX_SNAPSHOT):
            self.assertEqual(path,r.sender.queue.DOCKER_INPUT)
            self.assertEqual(limit,r.docker.MAX_BYTES)
            self.assertLessEqual(len(json.dumps(snapshot)),limit)
            return snapshot

        # Exercise the real module interface, not a fabricated namespace.
        self.assertIs(r.sender.queue.readonly.docker_status,r.docker)
        with patch.object(r.subprocess,"run") as run:
            run.return_value.returncode=0
            run.return_value.stdout=b"INPUT_OK\n"
            r.validate_sender_input(1001,1002)
            self.assertEqual(run.call_args.kwargs["user"],1001)
            self.assertEqual(run.call_args.kwargs["group"],1002)
            self.assertEqual(run.call_args.kwargs["extra_groups"],[])
            script=run.call_args.args[0][4]
            output=io.StringIO()
            with patch.object(r.sender,"guard") as guard, \
                    patch.object(r.sender,"read_sources") as sources, \
                    patch.object(r.native,"read_snapshot_data",side_effect=read), \
                    patch.object(r.docker,"validate_snapshot",wraps=r.docker.validate_snapshot) as validate, \
                    patch.object(sys,"argv",["-c",str(r.sender.INSTALL)]), \
                    patch.object(sys,"path",list(sys.path)),redirect_stdout(output):
                exec(compile(script,"<sender-probe>","exec"),{})
            self.assertEqual(output.getvalue(),"INPUT_OK\n")
            guard.assert_called_once_with(True)
            sources.assert_called_once_with()
            validate.assert_called_once_with(snapshot)
            run.return_value.stdout=b"private sentinel"
            with self.assertRaises(ValueError):
                r.validate_sender_input(1001,1002)

    def test_complete_cutover_never_replaces_or_starts_programs(self):
        from contextlib import nullcontext
        digest="a"*64
        report={"plan_sha256":digest}
        data={"units/"+u:b"unit" for u in (*r.OBSERVER_UNITS,*r.NEW_UNITS)}
        with patch.object(r.pilot,"lifecycle_lock",return_value=nullcontext()), \
                patch.object(r,"staged_plan",return_value=(report,data)), \
                patch.object(r,"require_marker") as require, \
                patch.object(r.os.path,"lexists",return_value=False), \
                patch.object(r.pilot,"trusted_bytes",return_value=b"original"), \
                patch.object(r,"blob",return_value=r.PINS["units"][r.OBSERVER_UNITS[0]]), \
                patch.object(r,"verify_cutover") as verify, \
                patch.object(r,"stopped_timer"),patch.object(r,"wait_idle"), \
                patch.object(r,"checked_unit",return_value={"Result":"success","ExecMainStatus":"0"}), \
                patch.object(r,"ctl") as ctl,patch.object(r,"marker") as marker:
            result=r.complete_cutover(digest)
            require.assert_called_once_with(r.STARTED,digest)
            self.assertEqual(verify.call_count,2)
            marker.assert_called_once_with(r.COMPLETED,digest)
            self.assertFalse(result["notification_timer_enabled"])
            ctl.assert_not_called()
            marker.reset_mock()
            verify.side_effect=ValueError("input refused")
            with self.assertRaises(ValueError):
                r.complete_cutover(digest)
            marker.assert_not_called()
            ctl.assert_not_called()

    def test_transport_validation_drops_privileges_and_suppresses_contents(self):
        with patch.object(r.subprocess,"run") as run:
            run.return_value.returncode=0
            run.return_value.stdout=b"POLICY_OK\n"
            r.validate_transport(1001,1002)
            self.assertEqual(run.call_args.kwargs["user"],1001)
            self.assertEqual(run.call_args.kwargs["group"],1002)
            self.assertEqual(run.call_args.kwargs["extra_groups"],[])
            run.return_value.stdout=b"private sentinel"
            with self.assertRaises(ValueError):
                r.validate_transport(1001,1002)


if __name__=="__main__":
    unittest.main()
