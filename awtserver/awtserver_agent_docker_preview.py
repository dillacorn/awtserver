"""Offline Docker image cleanup preview rules.

This module does not talk to Docker, accept remote input, persist state, or
authorize deletion. A future trusted collector must establish inventory
completeness, protected references, provenance and maintenance exclusion.
Sampled unused age is not proof of continuous disuse.
"""
from __future__ import annotations

import hashlib
import json
import re

IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
HEX = re.compile(r"[0-9a-f]{64}")
MAX_OBJECTS = 4096
MAX_AGE = 365 * 86400
MAX_GAP = 3600


def exact(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        raise ValueError("Unexpected preview schema")


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid preview integer")
    return value


def identifier(value, pattern=IMAGE):
    if type(value) is not str or not pattern.fullmatch(value):
        raise ValueError("Invalid full object identity")
    return value


def ids(value, pattern=IMAGE):
    if type(value) is not list or len(value) > MAX_OBJECTS:
        raise ValueError("Invalid bounded identity list")
    result = {identifier(item, pattern) for item in value}
    if len(result) != len(value):
        raise ValueError("Duplicate object identity")
    return result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


def policy_key(policy):
    exact(policy, ("scope", "retention_seconds", "max_gap_seconds",
                   "protected", "rollback", "future"))
    identifier(policy["scope"], HEX)
    integer(policy["retention_seconds"], 86400, MAX_AGE)
    integer(policy["max_gap_seconds"], 1, MAX_GAP)
    if policy["max_gap_seconds"] >= policy["retention_seconds"]:
        raise ValueError("Observation gap must be shorter than retention")
    protected = set()
    normalized = dict(policy)
    for name in ("protected", "rollback", "future"):
        selected = ids(policy[name])
        protected.update(selected)
        normalized[name] = sorted(selected)
    return digest(normalized), protected


def inventory(snapshot):
    exact(snapshot, ("scope", "observed_at", "complete", "protection_complete",
                     "images", "dangling", "containers"))
    identifier(snapshot["scope"], HEX)
    integer(snapshot["observed_at"], 1, 2**63 - 1)
    for name in ("complete", "protection_complete"):
        if type(snapshot[name]) is not bool:
            raise ValueError("Invalid completeness flag")
    images = snapshot["images"]
    containers = snapshot["containers"]
    if (type(images) is not list or len(images) > MAX_OBJECTS
            or type(containers) is not list or len(containers) > MAX_OBJECTS):
        raise ValueError("Oversized inventory")
    by_id = {}
    parents = set()
    for item in images:
        exact(item, ("id", "tagged", "has_digest", "parent"))
        image = identifier(item["id"])
        if image in by_id or any(type(item[k]) is not bool for k in ("tagged", "has_digest")):
            raise ValueError("Invalid image inventory")
        parent = item["parent"]
        if parent is not None:
            parents.add(identifier(parent))
            if parent == image:
                raise ValueError("Self-parent image")
        by_id[image] = item
    referenced = set()
    container_ids = set()
    for item in containers:
        exact(item, ("id", "image"))
        cid = identifier(item["id"], HEX)
        if cid in container_ids:
            raise ValueError("Duplicate container")
        container_ids.add(cid)
        referenced.add(identifier(item["image"]))
    dangling = ids(snapshot["dangling"])
    if not (dangling | parents | referenced) <= by_id.keys():
        raise ValueError("Incomplete image identity graph")
    if any(by_id[image]["tagged"] for image in dangling):
        raise ValueError("Dangling and tagged inventory conflict")
    return by_id, dangling, referenced, parents


def previous_history(previous, key, now, max_gap):
    if previous is None:
        return {}, "initial"
    exact(previous, ("policy_key", "last_seen", "first_seen"))
    identifier(previous["policy_key"], HEX)
    last = integer(previous["last_seen"], 1, 2**63 - 1)
    first = previous["first_seen"]
    if type(first) is not dict or len(first) > MAX_OBJECTS:
        raise ValueError("Invalid preview history")
    for image, observed in first.items():
        identifier(image)
        integer(observed, 1, last)
    if now < last:
        raise ValueError("Clock regression; discard eligibility history after review")
    if previous["policy_key"] != key:
        return {}, "policy_changed"
    if now - last > max_gap:
        return {}, "observation_gap"
    return first, "retained"


def preview(policy, snapshot, previous=None, *, now):
    """Return only sampled candidates and replacement history.

    The caller must atomically preserve history, invalidate it on any failed
    observation/exception, and never reuse it as an execution authorization.
    The supplied scope is an opaque enrolled host/boot/daemon/filesystem
    fingerprint, not something this pure evaluator can authenticate.
    """
    integer(now, 1, 2**63 - 1)
    key, protected = policy_key(policy)
    images, dangling, referenced, parents = inventory(snapshot)
    sampled = snapshot["observed_at"]
    prior, history_status = previous_history(previous, key, sampled, policy["max_gap_seconds"])
    result = {"schema": 1, "operation": "docker_unused_image_cleanup",
              "execution_authorized": False, "preview_only": True,
              "continuous_disuse_verified": False, "candidates": [], "excluded": [],
              "history": None, "history_status": history_status}
    if (snapshot["scope"] != policy["scope"] or not 0 <= now - sampled <= 30
            or not snapshot["complete"] or not snapshot["protection_complete"]
            or not protected <= images.keys()):
        result.update(status="review_required", history_status="invalidated")
        return result
    first = {}
    for image in sorted(images):
        row = images[image]
        reasons = []
        if image not in dangling:
            reasons.append("not_dangling")
        if row["tagged"]:
            reasons.append("tagged")
        if row["has_digest"]:
            reasons.append("digest_reference")
        if image in protected:
            reasons.append("protected_or_retained")
        if image in referenced:
            reasons.append("container_reference")
        if image in parents:
            reasons.append("parent_image")
        if not reasons:
            first[image] = prior.get(image, sampled)
            age = sampled - first[image]
            if age >= policy["retention_seconds"]:
                result["candidates"].append({"image_id": image, "sampled_unused_seconds": age})
                continue
            reasons.append("retention_not_met")
        result["excluded"].append({"image_id": image, "reasons": reasons})
    result.update(status="preview_ready", history={"policy_key": key, "last_seen": sampled,
                                                   "first_seen": first})
    return result
