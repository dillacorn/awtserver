"""One-shot ntfy submission using the existing private outbox, VM prototype.

A single selected delivery channel per outbox; no mail/ntfy fanout.
No server configuration, automatic retries, remote arguments or action authority.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import stat
import sys

import awtserver_agent_native_status as native
import awtserver_agent_notifications as queue
import awtserver_agent_notification_mail_vm as delivery

POLICY = Path("/etc/awtserver-agent/notification-ntfy.json")
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")
TOKEN = re.compile(r"tk_[A-Za-z0-9_-]{16,128}")
REPLY_LIMIT = 8192
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError,
          http.client.HTTPException)


def validate_policy(value):
    if (type(value) is not dict
            or not native.integer(value.get("schema_version"), 1, 2)
            or type(value.get("host")) is not str or len(value["host"]) > 253
            or not HOST.fullmatch(value["host"]) or value["host"] == "ntfy.sh"
            or type(value.get("topic")) is not str or not TOPIC.fullmatch(value["topic"])):
        raise ValueError("Invalid private ntfy enrollment")
    if value["schema_version"] == 1:
        if (set(value) != {"schema_version", "host", "topic", "token"}
                or type(value["token"]) is not str or not TOKEN.fullmatch(value["token"])):
            raise ValueError("Invalid authenticated ntfy enrollment")
        return value["host"], value["topic"], value["token"]
    # Explicitly selected by the local operator after verifying private
    # Tailscale Serve exposure. A DNS suffix alone is not an ACL check.
    if (set(value) != {"schema_version", "host", "topic", "access"}
            or value["access"] != "private_tailnet"
            or not value["host"].endswith(".ts.net")
            or len(value["host"].split(".")) < 4):
        raise ValueError("Invalid private tailnet ntfy enrollment")
    return value["host"], value["topic"], None


def read_policy():
    before = POLICY.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
            or before.st_gid != os.getegid() or stat.S_IMODE(before.st_mode) != 0o640
            or before.st_nlink != 1):
        raise ValueError("Expected root-owned private ntfy enrollment")
    result = validate_policy(native.read_snapshot_data(POLICY))
    if native._snapshot_signature(before) != native._snapshot_signature(POLICY.lstat()):
        raise ValueError("Ntfy enrollment changed")
    return result


TITLES = {
    "resource_cpu": "High CPU usage",
    "resource_ram": "High RAM usage",
    "resource_swap": "High swap usage",
    "resource_unavailable": "Resource check unavailable",
    "root_capacity": "Low root disk space",
    "root_inodes": "Low root inode space",
    "root_read_only": "Root filesystem read-only",
    "root_unavailable": "Root storage check unavailable",
    "docker_failed": "Container stopped",
    "docker_unhealthy": "Container unhealthy",
    "docker_missing": "Container missing",
    "docker_unavailable": "Docker check unavailable",
    "unit_failed": "Service failed",
    "unit_unavailable": "Service check unavailable",
    "systemd_unavailable": "Service check unavailable",
}


def payload(event):
    # Keep identifiers/timestamps in the local outbox, not the phone message.
    target = event.get("target", "")
    prefix = target.removeprefix("docker:") + ": " if isinstance(target, str) and target.startswith("docker:") else ""
    raw = (prefix + event["summary"]).encode("utf-8")
    if not 0 < len(raw) <= 2048:
        raise ValueError("Invalid notification size")
    return raw


def publish(policy, event):
    title = "Awtserver: " + TITLES.get(event["kind"], "Review required")
    publish_message(policy, payload(event), title)


def publish_message(policy, body, title):
    # Internal transport only: callers must supply fixed reviewed text.
    if (type(body) is not bytes or not 0 < len(body) <= 2048
            or title not in ({"Awtserver: Review required", "Awtserver: review required", "Awtserver: test notification"}
                             | {"Awtserver: "+value for value in TITLES.values()})):
        raise ValueError("Invalid notification message")
    host, topic, token = policy
    # Direct HTTPS, standard certificate and hostname verification.
    # http.client does not follow redirects or use proxy environment variables.
    # Only the fixed topic is requested; credentials never appear in a URL.
    connection = http.client.HTTPSConnection(host, port=443, timeout=10,
                                              context=ssl.create_default_context())
    try:
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": title,
            "Priority": "default",
        }
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        connection.request("POST", "/" + topic, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Ntfy did not accept submission")
        raw = response.read(REPLY_LIMIT + 1)
        if not 0 < len(raw) <= REPLY_LIMIT:
            raise ValueError("Invalid ntfy response size")
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=native._unique_pairs)
        if (type(result) is not dict or result.get("event") != "message"
                or result.get("topic") != topic or result.get("message") != body.decode("utf-8")
                or type(result.get("id")) is not str
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", result["id"])):
            raise ValueError("Unconfirmed ntfy acceptance")
    finally:
        connection.close()


def submit_one(directory, confirmed):
    delivery.guard(confirmed)
    return submit_enrolled(directory)


def submit_enrolled(directory, *, allow_distinct_after_interruption=False):
    # Internal shared delivery logic; entry points enforce their own guards.
    policy = read_policy()
    state, event = delivery.claim(directory, allow_distinct_after_interruption=allow_distinct_after_interruption)
    report = {"submission_state": state, "event_id": None,
              "delivery_verified": False, "execution_authorized": False,
              "incident_closure_authorized": False}
    if event is None:
        return report
    report["event_id"] = event["event_id"]
    if state == "claimed_with_unresolved":
        report["prior_submissions_need_review"] = True
    outcome = "uncertain"
    try:
        if read_policy() != policy:
            raise ValueError("Ntfy enrollment changed")
        publish(policy, event)
        outcome = "submitted"
    except ERRORS:
        # Refusal, timeout or lost reply may follow remote acceptance.
        # Preserve the durable attempt; never automatically replay it.
        pass
    delivery.finish(directory, event["event_id"], outcome)
    report["submission_state"] = outcome
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        result = submit_one(args.state_dir, args.confirm_vm)
    except ERRORS + (sqlite3.Error, delivery.subprocess.SubprocessError):
        print("ERROR: ntfy submission refused or uncertain; inspect local outbox", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(result["submission_state"] in ("uncertain", "submission_needs_review"))


if __name__ == "__main__":
    sys.exit(main())
