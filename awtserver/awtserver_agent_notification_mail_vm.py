"""One-shot unprivileged local MTA submission on the designated Debian VM.

No mail server installation, SMTP credentials, scheduler, remote tool or repair.
The local operator enrolls one recipient; a submission is not delivery proof.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
import stat
import subprocess
import sys
import time

import awtserver
import awtserver_agent_native_status as native
import awtserver_agent_notifications as queue
import awtserver_agent_pilot as pilot

POLICY = Path("/etc/awtserver-agent/notification-mail.json")
SENDMAIL = Path("/usr/sbin/sendmail")
COOLDOWN = 60
INTERRUPTED_CLAIM_GRACE = 180  # twice the scheduled ntfy service deadline
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
RECIPIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+%-]{0,63}@[A-Za-z0-9][A-Za-z0-9.-]{0,189}\.[A-Za-z]{2,63}")


def guard(confirmed):
    # The existing root-only apply_guard remains untouched. This separate
    # unprivileged worker is subject to the same platform/OMV/VM restrictions.
    if not confirmed or os.geteuid() == 0:
        raise ValueError("Explicit VM confirmation and unprivileged identity required")
    info = awtserver.parse_os_release()
    if (info.get("ID") != "debian" or info.get("VERSION_ID") != "13"
            or awtserver.omv_present() or platform.node() != "awtserver-agent-test"
            or platform.machine() != "x86_64"):
        raise ValueError("Expected designated disposable Debian VM")
    subprocess.run(["/usr/bin/systemd-detect-virt", "--vm", "--quiet"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env=ENV, timeout=5, check=True)


def read_policy():
    value = native.read_snapshot_data(POLICY)
    if (type(value) is not dict or set(value) != {"schema_version", "recipient"}
            or not native.integer(value["schema_version"], 1, 1)
            or type(value["recipient"]) is not str or len(value["recipient"]) > 254
            or not RECIPIENT.fullmatch(value["recipient"])):
        raise ValueError("Invalid mail enrollment")
    return value["recipient"]


def mail_binary():
    # Debian alternatives may use symlinks; verify the resolved executable
    # and its canonical ancestry rather than changing the host MTA.
    pilot.trusted_directory(SENDMAIL.parent)
    path = SENDMAIL.resolve(strict=True)
    pilot.trusted_directory(path.parent)
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or not info.st_mode & 0o111):
        raise ValueError("Untrusted local MTA executable")
    return path, native._snapshot_signature(info)


def claim(directory, *, allow_distinct_after_interruption=False):
    with queue.transaction(directory, create=False, upgrade=True) as db:
        now = int(time.time())
        checkpoint = db.execute("SELECT last_seen FROM checkpoint WHERE singleton=1").fetchone()
        if not native.integer(now, 1, native.MAX_EPOCH) or (checkpoint and now < checkpoint[0]):
            raise ValueError("Notification clock uncertain")
        unresolved = db.execute("SELECT MAX(attempted_at) FROM delivery WHERE state='submitting'").fetchone()[0]
        if unresolved is not None:
            if (not native.integer(unresolved, 1, now)
                    or not allow_distinct_after_interruption
                    or now - unresolved < INTERRUPTED_CLAIM_GRACE):
                return "submission_needs_review", None
            # Never replay or close an ambiguous claim. A distinct event may
            # still be submitted by the scheduled ntfy cycle after its grace.
        last = db.execute("SELECT MAX(attempted_at) FROM delivery").fetchone()[0]
        if last is not None:
            if now < last:
                raise ValueError("Notification clock regressed")
            if now - last < COOLDOWN:
                return "cooldown", None
        row = db.execute("SELECT * FROM outbox WHERE event_id NOT IN (SELECT event_id FROM delivery) "
                         "ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return ("submission_needs_review" if unresolved is not None else "no_pending_event"), None
        event = queue.project_event(row, db=db)
        if event["observed_at"] > now:
            raise ValueError("Future event")
        db.execute("INSERT INTO delivery VALUES (?,?,'submitting',NULL)",
                   (event["event_id"], now))
        return ("claimed_with_unresolved" if unresolved is not None else "claimed"), event


def finish(directory, event_id, state):
    if state not in ("submitted", "uncertain"):
        raise ValueError("Invalid submission outcome")
    with queue.transaction(directory, create=False) as db:
        row = db.execute("SELECT * FROM delivery WHERE event_id=?", (event_id,)).fetchone()
        now = int(time.time())
        if row is None or row["state"] != "submitting" or now < row["attempted_at"]:
            raise ValueError("Submission reservation uncertain")
        db.execute("UPDATE delivery SET state=?,finished_at=? WHERE event_id=?",
                   (state, now, event_id))


def message(event, recipient):
    # Header values are fixed or strictly validated. Never include raw log
    # text, model output, arbitrary recipients, or current-health claims.
    if not RECIPIENT.fullmatch(recipient) or len(recipient) > 254:
        raise ValueError("Invalid recipient")
    identity = event["event_id"]
    if event["kind"] in queue.HEALTH_KINDS:
        subject = "Server health observation requires review"
        context = ("Historical advisory observation; current namespace root only."
                   if event["target"] == "root" else
                   "Historical advisory observation; application health not verified.")
        target_line = f"Target: {event['target']}. "
    else:
        subject = "SnapRAID observation requires review"
        context = "Historical advisory observation; native backup success not verified."
        target_line = ""
    return (f"To: {recipient}\n"
            f"Subject: [awtserver] {subject}\n"
            f"Message-ID: <awtserver-{identity}@awtserver.local>\n"
            "Content-Type: text/plain; charset=UTF-8\n\n"
            f"{target_line}{event['summary']}\n"
            f"Observed at UTC epoch {event['observed_at']}; event {identity}.\n"
            f"{context}\n"
            f"{event['next_step']}\n")


def submit_one(directory, confirmed):
    guard(confirmed)
    recipient = read_policy()
    binary = mail_binary()
    state, event = claim(directory)
    report = {"submission_state": state, "event_id": None,
              "delivery_verified": False, "execution_authorized": False,
              "incident_closure_authorized": False}
    if event is None:
        return report
    report["event_id"] = event["event_id"]
    outcome = "uncertain"
    try:
        if read_policy() != recipient or mail_binary() != binary:
            raise ValueError("Mail enrollment changed")
        subprocess.run([str(binary[0]), "-t", "-oi"],
                       input=message(event, recipient).encode("utf-8"),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=ENV, cwd="/", timeout=20, check=True)
        outcome = "submitted"
    except (OSError, ValueError, subprocess.SubprocessError):
        # Even a failed exit/timeout may follow an accepted message. Never
        # automatically replay the same event.
        pass
    finish(directory, event["event_id"], outcome)
    report["submission_state"] = outcome
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--confirm-vm", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        result = submit_one(args.state_dir, args.confirm_vm)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error,
            subprocess.SubprocessError, OverflowError, RecursionError):
        print("ERROR: notification submission refused or uncertain; inspect local outbox", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(result["submission_state"] in ("uncertain", "submission_needs_review"))


if __name__ == "__main__":
    sys.exit(main())

