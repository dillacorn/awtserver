"""Fixed destination, sanitized ntfy payload and durable single-channel attempts."""
import http.client
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notification_ntfy_vm as ntfy
import awtserver_agent_notifications as queue

POLICY = ("notify.example.invalid", "awtserver-test", "tk_synthetic_test_token_123456")
EVENT = {"event_id": "a"*32, "observed_at": 10000, "kind": "overdue_completion",
         "summary": queue.KINDS["overdue_completion"][1],
         "next_step": queue.KINDS["overdue_completion"][2]}


class TransportTests(unittest.TestCase):
    def test_policy_rejects_urls_and_injection(self):
        valid = dict(schema_version=1, host=POLICY[0], topic=POLICY[1], token=POLICY[2])
        self.assertEqual(ntfy.validate_policy(valid), POLICY)
        for key, value in (("host", "https://notify.example.invalid"), ("host", "ntfy.sh"),
                           ("host", "example.invalid:443"), ("host", "a@b.invalid"),
                           ("topic", "../private"), ("topic", "test?x=y"),
                           ("token", "tk_abc\r\nOther: private"), ("schema_version", True)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                ntfy.validate_policy({**valid, key: value})
        with self.assertRaises(ValueError):
            ntfy.validate_policy({**valid, "extra": "private-sentinel"})

    def test_explicit_private_tailnet_policy(self):
        valid = dict(schema_version=2, host="notify.example.ts.net",
                     topic=POLICY[1], access="private_tailnet")
        self.assertEqual(ntfy.validate_policy(valid),
                         ("notify.example.ts.net", POLICY[1], None))
        for value in (
            {**valid, "host": "notify.example.invalid"},
            {**valid, "host": "example.ts.net"},
            {**valid, "host": "notify.example.ts.net.other.invalid"},
            {**valid, "host": "ntfy.sh"},
            {**valid, "access": "anonymous"},
            {**valid, "token": POLICY[2]},
            {**valid, "schema_version": 1},
            {k: v for k, v in valid.items() if k != "access"},
            {k: v for k, v in valid.items() if k != "host"},
        ):
            with self.assertRaises(ValueError):
                ntfy.validate_policy(value)

    def test_private_tailnet_sends_no_authorization_header(self):
        policy = ("notify.example.ts.net", POLICY[1], None)
        with patch.object(ntfy.http.client, "HTTPSConnection") as factory:
            conn = factory.return_value
            self.response(conn)
            ntfy.publish(policy, EVENT)
            self.assertEqual(factory.call_args.args, (policy[0],))
            self.assertTrue(factory.call_args.kwargs["context"].check_hostname)
            self.assertNotIn("Authorization", conn.request.call_args.kwargs["headers"])
            conn.request.assert_called_once()
            conn.close.assert_called_once()

    def response(self, conn, **updates):
        result = dict(event="message", topic=POLICY[1], id="testid",
                      message=ntfy.payload(EVENT).decode())
        result.update(updates)
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(result).encode()
        return response

    def test_exact_tls_request(self):
        with patch.object(ntfy.http.client, "HTTPSConnection") as factory:
            conn = factory.return_value
            self.response(conn)
            ntfy.publish(POLICY, EVENT)
        args, kwargs = factory.call_args
        self.assertEqual(args, (POLICY[0],))
        self.assertEqual(kwargs["port"], 443)
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        args, kwargs = conn.request.call_args
        self.assertEqual(args, ("POST", "/" + POLICY[1]))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + POLICY[2])
        self.assertNotIn(POLICY[2].encode(), kwargs["body"])
        self.assertNotIn(EVENT["event_id"].encode(), kwargs["body"])
        self.assertEqual(kwargs["body"], EVENT["summary"].encode())
        self.assertNotIn(b"UTC epoch", kwargs["body"])
        self.assertNotIn(b"No automatic repair", kwargs["body"])
        conn.close.assert_called_once()

    def test_no_redirect_or_ambiguous_acceptance(self):
        for status in (301, 307, 401, 403, 429, 500):
            with patch.object(ntfy.http.client, "HTTPSConnection") as factory:
                conn = factory.return_value
                self.response(conn).status = status
                with self.assertRaises(ValueError):
                    ntfy.publish(POLICY, EVENT)
                conn.request.assert_called_once()
                conn.close.assert_called_once()
        for updates in ({"topic": "other"}, {"message": "private-sentinel"}, {"id": []}):
            with patch.object(ntfy.http.client, "HTTPSConnection") as factory:
                self.response(factory.return_value, **updates)
                with self.assertRaises(ValueError) as error:
                    ntfy.publish(POLICY, EVENT)
                self.assertNotIn("private-sentinel", str(error.exception))
        with patch.object(ntfy.http.client, "HTTPSConnection") as factory:
            self.response(factory.return_value).read.return_value = b"x" * (ntfy.REPLY_LIMIT+1)
            with self.assertRaises(ValueError):
                ntfy.publish(POLICY, EVENT)


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 10000
        for target, name, kw in (
                (ntfy.delivery.time, "time", dict(side_effect=lambda: self.now)),
                (ntfy.delivery, "guard", dict()),
                (ntfy, "read_policy", dict(return_value=POLICY)),
                (ntfy, "publish", dict())):
            mock = patch.object(target, name, **kw)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)
        with queue.transaction(self.directory, create=True) as db:
            db.execute("INSERT INTO outbox VALUES (?,?,?,?,?)",
                       ("a"*32, self.now, "overdue_completion", self.now-600, self.now-300))

    def test_submission_not_delivery_and_no_replay(self):
        result = ntfy.submit_one(self.directory, True)
        self.assertEqual(result["submission_state"], "submitted")
        self.assertFalse(result["delivery_verified"])
        self.assertFalse(result["execution_authorized"])
        self.assertNotIn(POLICY[2], str(result))
        self.now += 61
        self.assertEqual(ntfy.submit_one(self.directory, True)["submission_state"], "no_pending_event")
        self.publish.assert_called_once()
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"], {"submitted": 1})

    def test_timeout_not_replayed(self):
        self.publish.side_effect = TimeoutError("private-sentinel")
        result = ntfy.submit_one(self.directory, True)
        self.assertEqual(result["submission_state"], "uncertain")
        self.assertNotIn("private-sentinel", str(result))
        self.now += 61
        self.assertEqual(ntfy.submit_one(self.directory, True)["submission_state"], "no_pending_event")
        self.publish.assert_called_once()

    def test_policy_change_refuses_send(self):
        self.read_policy.side_effect = [POLICY, (POLICY[0], "other", POLICY[2])]
        self.assertEqual(ntfy.submit_one(self.directory, True)["submission_state"], "uncertain")
        self.publish.assert_not_called()

    def test_missing_policy_leaves_pending(self):
        self.read_policy.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            ntfy.submit_one(self.directory, True)
        self.publish.assert_not_called()
        self.assertEqual(queue.list_pending(self.directory)["pending_count"], 1)

    def test_interrupted_claim_blocks(self):
        ntfy.delivery.claim(self.directory)
        self.now += 61
        self.assertEqual(ntfy.submit_one(self.directory, True)["submission_state"], "submission_needs_review")
        self.publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
