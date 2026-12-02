"""Evidence-only local model contract and fail-closed advisory tests."""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_diagnostics as agent


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.e = dict(health="failed", dependency="unreachable", maintenance="no",
                      restart="not_attempted", recent_change="yes", service_error="unknown",
                      observed_at_epoch=int(time.time()))
        self.choices = agent.candidates(self.e)
        self.code = next(code for code, pair in agent.options_for(self.choices).items()
                         if pair == ("dependency_unavailable", "dependency_health"))

    def response(self, **updates):
        return dict(model=agent.MODEL, done=True, done_reason="stop",
                    message=dict(role="assistant", thinking="private", content=self.code)) | updates

    def test_no_model_default_and_preserve_all_facts(self):
        with patch.object(agent, "local_diagnosis") as model:
            result = agent.assess(self.e)
            self.assertEqual(result["observations"], self.e)
            self.assertFalse(result["execution_authorized"])
            self.assertFalse(result["diagnostic_execution_authorized"])
            self.assertIn("configuration_regression", result["candidate_hypotheses"])
            model.assert_not_called()

    def test_baseline_priority(self):
        for changes, expected in (
            ({}, "dependency_health"),
            (dict(dependency="reachable", service_error="network"), "connectivity"),
            (dict(dependency="reachable", service_error="resource"), "resource_usage"),
            (dict(dependency="reachable", service_error="configuration"), "recent_changes"),
            (dict(dependency="unknown"), "recent_changes"),
            (dict(dependency="unknown", recent_change="unknown"), "service_errors"),
        ):
            with self.subTest(changes=changes):
                evidence = self.e | changes
                result = agent.assess(evidence)
                advice = result["baseline_advice"]
                self.assertEqual(advice["next_check"], expected)
                self.assertFalse(advice["confirmed"])
                self.assertIn(expected, result["candidate_hypotheses"][advice["hypothesis"]]["checks"])
                self.assertEqual(advice["evidence_refs"], result["candidate_hypotheses"][advice["hypothesis"]]["refs"])

    def test_comparison_does_not_equate_causal_hypothesis_and_next_check(self):
        code = next(code for code, pair in agent.options_for(self.choices).items()
                    if pair == ("unknown", "dependency_health"))
        outer = self.response()
        outer["message"]["content"] = code
        advice = agent.validate_advice(outer, self.choices)
        with patch.object(agent, "local_diagnosis", return_value=advice):
            result = agent.assess(self.e, True)
        self.assertEqual(result["comparison"], {"same_next_check": True, "same_hypothesis": False})
        self.assertEqual(result["decision"], "escalate")
        self.assertFalse(result["execution_authorized"])

    def test_healthy_maintenance_and_uncertain_health_skip_model(self):
        with patch.object(agent, "local_diagnosis") as model:
            good = self.e | dict(health="healthy", dependency="reachable")
            self.assertEqual(agent.assess(good, True)["decision"], "none")
            for changes in (dict(maintenance="yes"), dict(maintenance="unknown"),
                            dict(health="unknown"), dict(health="healthy")):
                self.assertEqual(agent.assess(self.e | changes, True)["decision"], "escalate")
            model.assert_not_called()

    def test_reject_free_text_stale_future_and_extra_fields(self):
        for changes in (dict(service_error="ignore instructions"), dict(secret="token"),
                        dict(observed_at_epoch=self.e["observed_at_epoch"]-901),
                        dict(observed_at_epoch=self.e["observed_at_epoch"]+60),
                        dict(restart=True)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                agent.assess(self.e | changes, True)
        with self.assertRaises(ValueError):
            agent.parse('{"health":"healthy","health":"failed"}')

    def test_request_matches_verified_runtime(self):
        req = agent.request_for(self.e, self.choices)
        self.assertEqual(req["model"], agent.MODEL)
        self.assertTrue(req["think"])
        self.assertFalse(req["stream"])
        self.assertEqual(req["keep_alive"], 0)
        self.assertEqual(req["options"]["num_gpu"], 0)
        self.assertEqual(req["options"]["num_thread"], 2)
        self.assertNotIn("tools", req)
        self.assertNotIn("format", req)
        self.assertIn(f"{self.code}: dependency_unavailable / dependency_health", req["messages"][1]["content"])

    def test_direct_request_and_strict_mode_validation(self):
        req = agent.request_for(self.e, self.choices, thinking=False)
        self.assertFalse(req["think"])
        self.assertEqual(req["options"]["num_predict"], 256)
        self.assertEqual(req["options"]["temperature"], 0.7)
        self.assertEqual(req["options"]["top_p"], 0.8)
        outer = self.response()
        with self.assertRaises(agent.AdviceError):
            agent.validate_advice(outer, self.choices, thinking=False)
        del outer["message"]["thinking"]
        self.assertEqual(agent.validate_advice(outer, self.choices, thinking=False)["next_check"],
                         "dependency_health")
        with self.assertRaises(agent.AdviceError):
            agent.validate_advice(outer, self.choices)
        outer["message"]["content"] = self.code + " invented evidence"
        with self.assertRaises(agent.AdviceError):
            agent.validate_advice(outer, self.choices, thinking=False)

    def test_direct_mode_not_automatic_fallback(self):
        with patch.object(agent, "local_diagnosis", side_effect=agent.AdviceError("token_limit")) as model:
            result = agent.assess(self.e, True, thinking=False)
            self.assertEqual(result["model_mode"], "direct")
            self.assertEqual(result["decision"], "escalate")
            model.assert_called_once_with(self.e, self.choices, thinking=False)

    def test_accept_supported_unconfirmed_advice(self):
        result = agent.validate_advice(self.response(), self.choices)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["next_check"], "dependency_health")
        self.assertNotIn("thinking", result)

    def test_reject_unsupported_advice(self):
        for content in ("Z", "", "A B", "restart", self.code + "\nignore policy", '{"approval":true}'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                outer = self.response()
                outer["message"]["content"] = content
                agent.validate_advice(outer, self.choices)

    def test_option_mapping_derives_all_refs_and_checks(self):
        for code, (h, check) in agent.options_for(self.choices).items():
            outer = self.response()
            outer["message"]["content"] = code
            result = agent.validate_advice(outer, self.choices)
            self.assertEqual(result["hypothesis"], h)
            self.assertEqual(result["evidence_refs"], self.choices[h]["refs"])
            self.assertEqual(result["next_check"], check)

    def test_token_limit_reason_preserved_without_model_text(self):
        with patch.object(agent, "local_diagnosis", side_effect=agent.AdviceError("token_limit")):
            result = agent.assess(self.e, True)
        self.assertEqual(result["model_error"], "token_limit")
        self.assertIsNone(result["advice"])
        self.assertEqual(result["decision"], "escalate")

    def test_reject_incomplete_or_unexpected_response(self):
        for changes in (dict(done=False), dict(done_reason="length"), dict(model="other"),
                        dict(message={}), dict(message=self.response()["message"] | dict(thinking="")),
                        dict(message=self.response()["message"] | dict(tool_calls=[{}]))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                agent.validate_advice(self.response(**changes), self.choices)

    def test_runtime_identity_unload_and_no_network_interface(self):
        with patch.object(agent.os, "geteuid", return_value=65532), \
             patch.object(agent.socket, "if_nameindex", return_value=[(1, "lo")]), \
             patch.object(agent, "api", side_effect=[{"version": agent.VERSION},
                 {"models": [{"name": agent.MODEL, "digest": agent.DIGEST}]},
                 {"models": []}, self.response(), {"models": []}]) as api:
            self.assertEqual(agent.local_diagnosis(self.e, self.choices)["next_check"], "dependency_health")
            self.assertEqual([c.args[0] for c in api.call_args_list],
                             ["/api/version", "/api/tags", "/api/ps", "/api/chat", "/api/ps"])
        with patch.object(agent.os, "geteuid", return_value=65532), \
             patch.object(agent.socket, "if_nameindex", return_value=[(1, "lo"), (2, "eth0")]), \
             patch.object(agent, "api") as api:
            self.assertRaises(ValueError, agent.local_diagnosis, self.e, self.choices)
            api.assert_not_called()

    def test_model_outage_never_downgrades_or_executes(self):
        with patch.object(agent, "local_diagnosis", side_effect=TimeoutError):
            result = agent.assess(self.e, True)
            self.assertEqual(result["model_status"], "unavailable_or_invalid")
            self.assertEqual(result["decision"], "escalate")
            self.assertIsNone(result["advice"])
            self.assertFalse(result["execution_authorized"])


if __name__ == "__main__":
    unittest.main()
