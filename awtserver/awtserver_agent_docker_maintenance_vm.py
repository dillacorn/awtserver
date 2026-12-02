"""VM-only cooperative maintenance window; no Docker mutation or authority.

Trusted, separately reviewed local callers must hold this context for their
entire operation and independently verify completion before returning.
This is advisory locking, not proof that every Docker writer participates.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import time
import uuid

import awtserver_agent_docker_inventory_vm as inventory
import awtserver_agent_docker_preview as rules
import awtserver_agent_pilot as pilot


def save_record(fd, value):
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(payload) > 4096:
        raise ValueError("Maintenance record too large")
    temp = inventory.STATE / "maintenance.new"
    out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                  os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(out, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, inventory.STATE / "maintenance.json")
    os.fsync(fd)


@contextmanager
def window(actor, *, confirmed=False):
    """Reserve the shared local lock and discard sampled eligibility age.

    No CLI, shell execution, remote entrypoint or cleanup authorization.
    A normal return records the end of the cooperative window, not a
    verified maintenance outcome. Exceptions leave a durable review hold.
    """
    inventory.guard(confirmed)
    pilot.trusted_bytes(inventory.CODE / "awtserver_agent_docker_maintenance_vm.py")
    if type(actor) is not str or actor not in inventory.MAINTENANCE_ACTORS:
        raise ValueError("Unregistered maintenance actor")
    with inventory.lock() as fd:
        prior_record = inventory.require_idle_maintenance()
        policy = inventory.private_json(inventory.STATE / "policy.json")
        key, _ = rules.policy_key(policy)
        previous = inventory.load_history(policy, key)
        now = int(time.time())
        if prior_record is not None and now < prior_record["finished_at"]:
            raise ValueError("Maintenance clock regression")
        scope = inventory.scope(time.monotonic() + 30)
        if scope != policy["scope"]:
            raise ValueError("Foreign maintenance scope")
        started = int(time.time())
        if started < now or (previous is not None and started < previous["last_seen"]):
            raise ValueError("Maintenance clock regression")
        record = dict(schema=1, state="pending", actor=actor,
                      window_id=uuid.uuid4().hex, scope=scope,
                      started_at=started, finished_at=None)
        # Both records must be durable before a trusted caller can act.
        # Any partial write or interrupted window prevents a later preview.
        save_record(fd, record)
        inventory.save(fd, dict(schema=1, state="pending", history=previous))
        yield record["window_id"]
        # Do not clear an uncertain window merely because a lock was released.
        if inventory.scope(time.monotonic() + 30) != scope:
            raise ValueError("Maintenance scope changed")
        if inventory.private_json(inventory.STATE / "policy.json") != policy:
            raise ValueError("Maintenance policy changed")
        if inventory.private_json(inventory.STATE / "maintenance.json") != record:
            raise ValueError("Maintenance record changed")
        if inventory.private_json(inventory.STATE / "history.json") != dict(
                schema=1, state="pending", history=previous):
            raise ValueError("Maintenance history changed")
        finished = int(time.time())
        if finished < started:
            raise ValueError("Maintenance clock regression")
        inventory.save(fd, dict(schema=1, state="invalidated", history=None))
        save_record(fd, dict(record, state="completed", finished_at=finished))
