"""Evidence-based service advisory pilot; no collectors or execution authority."""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import time

MODEL = "qwen3.5:4b-q4_K_M"
DIGEST = "d8b0f5e9760cd1682034f292d7ef72ec46f432149be0df7574bf2d6e92e38c04"
VERSION = "0.40.19"
MAX_INPUT = 2048
MAX_RESPONSE = 65536
MAX_AGE = 900
FIELDS = {
    "health": ("healthy", "failed", "unknown"),
    "dependency": ("reachable", "unreachable", "unknown"),
    "maintenance": ("yes", "no", "unknown"),
    "restart": ("attempted", "not_attempted", "unknown"),
    "recent_change": ("yes", "no", "unknown"),
    "service_error": ("network", "resource", "configuration", "none", "unknown"),
}
UNIT_RESULTS = {"success", "exit-code", "signal", "core-dump", "timeout", "watchdog",
                "resources", "protocol", "start-limit-hit", "oom-kill", "exec-condition",
                "exit-condition", "dependency", "assert", "condition", "unknown"}
UNIT_FIELDS = {"unit_result": UNIT_RESULTS - {"success", "unknown"},
               "dependency_unit_state": {"active", "inactive", "failed", "activating",
                                         "deactivating", "reloading", "maintenance", "refreshing", "unknown", "not_configured"}}
# These are advisory diagnostic IDs, not executable tools.
CHECKS = {
    "dependency_health": "Review the dependency's health and availability.",
    "connectivity": "Review connectivity evidence between service and dependency.",
    "resource_usage": "Review service and host resource pressure.",
    "recent_changes": "Review recent service configuration or deployment changes.",
    "service_errors": "Review bounded service error evidence.",
}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def parse(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def validate(value, now):
    base = set(FIELDS) | {"observed_at_epoch"}
    if type(value) is not dict or set(value) not in (base, base | set(UNIT_FIELDS)):
        raise ValueError("Invalid evidence fields")
    stamp = value["observed_at_epoch"]
    if type(stamp) is not int or not 0 <= now - stamp <= MAX_AGE:
        raise ValueError("Missing, stale or future evidence")
    for key, choices in FIELDS.items():
        if type(value[key]) is not str or value[key] not in choices:
            raise ValueError("Unrecognized evidence value")
    if "unit_result" in value:
        if value["health"] != "failed" or value["dependency"] != "unknown":
            raise ValueError("Inconsistent unit evidence")
        for key, choices in UNIT_FIELDS.items():
            if type(value[key]) is not str or value[key] not in choices:
                raise ValueError("Invalid unit evidence")
    return dict(value)


def candidates(e):
    # Only allow hypotheses supported by at least one concrete observation.
    result = {"unknown": {"refs": ["health"], "checks": list(CHECKS)}}
    if e["dependency"] == "unreachable":
        result["dependency_unavailable"] = {"refs": ["health", "dependency"],
                                             "checks": ["dependency_health", "connectivity"]}
    if e["service_error"] == "network":
        result["connectivity_failure"] = {"refs": ["health", "service_error"],
                                           "checks": ["connectivity", "dependency_health"]}
    if e["service_error"] == "resource":
        result["resource_pressure"] = {"refs": ["health", "service_error"],
                                       "checks": ["resource_usage"]}
    if e["service_error"] == "configuration" or e["recent_change"] == "yes":
        refs = ["health"] + (["service_error"] if e["service_error"] == "configuration"
                             else ["recent_change"])
        result["configuration_regression"] = {"refs": refs, "checks": ["recent_changes", "service_errors"]}
    if e.get("dependency_unit_state") == "failed":
        result["dependency_unit_failed"] = {"refs": ["health", "dependency_unit_state"],
                                            "checks": ["dependency_health"]}
    if "unit_result" in e:
        result["unit_failure_cause_unknown"] = {"refs": ["health", "unit_result"],
                                                "checks": ["service_errors", "recent_changes", "resource_usage"]}
        if e["unit_result"] in ("oom-kill", "resources"):
            result["unit_resource_failure"] = {"refs": ["health", "unit_result"],
                                               "checks": ["resource_usage", "service_errors"]}
    return result


def baseline_advice(e):
    """Prioritize observed failures before speculative causes; never confirm causality."""
    if e.get("dependency_unit_state") == "failed":
        h, check, refs = "dependency_unit_failed", "dependency_health", ["health", "dependency_unit_state"]
    elif e.get("unit_result") in ("oom-kill", "resources"):
        h, check, refs = "unit_resource_failure", "resource_usage", ["health", "unit_result"]
    elif e["dependency"] == "unreachable":
        h, check, refs = "dependency_unavailable", "dependency_health", ["health", "dependency"]
    elif e["service_error"] == "network":
        h, check, refs = "connectivity_failure", "connectivity", ["health", "service_error"]
    elif e["service_error"] == "resource":
        h, check, refs = "resource_pressure", "resource_usage", ["health", "service_error"]
    elif e["service_error"] == "configuration":
        h, check, refs = "configuration_regression", "recent_changes", ["health", "service_error"]
    elif e["recent_change"] == "yes":
        h, check, refs = "configuration_regression", "recent_changes", ["health", "recent_change"]
    elif "unit_result" in e:
        h, check, refs = "unit_failure_cause_unknown", "service_errors", ["health", "unit_result"]
    else:
        h, check, refs = "unknown", "service_errors", ["health"]
    return {"hypothesis": h, "evidence_refs": refs, "next_check": check,
            "next_check_description": CHECKS[check], "confirmed": False}


class AdviceError(ValueError):
    """Fixed, non-sensitive failure reason for the operator."""


def options_for(choices):
    pairs = [(h, check) for h, info in choices.items() for check in info["checks"]]
    return {chr(65 + i): (h, check) for i, (h, check) in enumerate(pairs)}


def request_for(e, choices, *, thinking=True):
    facts = "; ".join(f"{key}={e[key]}" for key in (*FIELDS, *UNIT_FIELDS) if key in e)
    options = "\n".join(f"{code}: {h} / {check}" for code, (h, check) in options_for(choices).items())
    return {"model": MODEL, "stream": False, "think": thinking, "keep_alive": 0,
            "messages": [
                {"role": "system", "content": "You are a read-only server incident analyst. Do not invent evidence or recommend changes."},
                {"role": "user", "content": f"Observations: {facts}.\nChoose the most useful unconfirmed hypothesis and next read-only check. "
                 f"If inconclusive, select an unknown hypothesis option. Answer with only one option letter.\n{options}"}],
            "options": {"num_ctx": 4096, "num_thread": 2, "num_gpu": 0, "num_predict": 2048 if thinking else 256,
                        "temperature": 1.0 if thinking else 0.7, "top_p": 0.95 if thinking else 0.8, "top_k": 20, "min_p": 0,
                        "presence_penalty": 1.5, "repeat_penalty": 1.0, "seed": 42}}


def validate_advice(outer, choices, *, thinking=True):
    if type(outer) is not dict or outer.get("model") != MODEL or outer.get("done") is not True:
        raise AdviceError("incomplete_or_wrong_model")
    if outer.get("done_reason") == "length":
        raise AdviceError("token_limit")
    if outer.get("done_reason") != "stop":
        raise AdviceError("unexpected_stop_reason")
    message = outer.get("message")
    if (type(message) is not dict or message.get("role") != "assistant" or message.get("tool_calls")
            or type(message.get("content")) is not str):
        raise AdviceError("invalid_message")
    trace = message.get("thinking", "")
    if type(trace) is not str or bool(trace.strip()) != thinking:
        raise AdviceError("unexpected_thinking_mode")
    code = message["content"].strip()
    options = options_for(choices)
    if code not in options:
        raise AdviceError("invalid_option" if code else "empty_answer")
    h, check = options[code]
    return {"hypothesis": h, "evidence_refs": list(choices[h]["refs"]), "next_check": check,
            "next_check_description": CHECKS[check], "confirmed": False}


def api(path, body=None, timeout=10):
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        conn.request("GET" if body is None else "POST", path,
                     None if body is None else json.dumps(body).encode("ascii"),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(MAX_RESPONSE + 1)
        if response.status != 200 or len(raw) > MAX_RESPONSE:
            raise ValueError("Unexpected local API response")
        return parse(raw)
    finally:
        conn.close()


def local_diagnosis(e, choices, *, thinking=True):
    if os.geteuid() == 0 or {n for _, n in socket.if_nameindex()} != {"lo"}:
        raise ValueError("Requires unprivileged process in isolated network namespace")
    if api("/api/version")["version"] != VERSION:
        raise ValueError("Unexpected Ollama version")
    entries = [x for x in api("/api/tags")["models"] if x["name"] == MODEL]
    if len(entries) != 1 or entries[0]["digest"] != DIGEST or api("/api/ps")["models"] != []:
        raise ValueError("Unexpected model identity or already loaded model")
    try:
        outer = api("/api/chat", request_for(e, choices, thinking=thinking), timeout=360 if thinking else 90)
    finally:
        for _ in range(20):
            if api("/api/ps")["models"] == []:
                break
            time.sleep(1)
        else:
            raise ValueError("Model unloading unverified")
    return validate_advice(outer, choices, thinking=thinking)


def assess(value, use_model=False, *, thinking=True):
    e = validate(value, int(time.time()))
    result = {"observations": e, "decision": "escalate", "model_status": "not_needed",
              "advice": None, "execution_authorized": False, "diagnostic_execution_authorized": False}
    if e["health"] == "healthy" and e["dependency"] != "unreachable" and e["service_error"] in ("none", "unknown"):
        result["decision"] = "none"
        return result
    if e["health"] != "failed" or e["maintenance"] != "no":
        return result
    choices = candidates(e)
    result.update({"model_status": "not_requested", "candidate_hypotheses": choices,
                   "baseline_advice": baseline_advice(e)})
    if ("unit_result" in e and e["dependency_unit_state"] not in ("active", "not_configured")) or e.get("unit_result") in ("oom-kill", "resources"):
        result["model_status"] = "not_needed"
        return result
    if use_model:
        result["model_mode"] = "thinking" if thinking else "direct"
        try:
            result["advice"] = local_diagnosis(e, choices, thinking=thinking)
            validate(e, int(time.time()))
            result["model_status"] = "advisory_only"
            result["comparison"] = {"same_next_check": result["advice"]["next_check"] == result["baseline_advice"]["next_check"],
                                    "same_hypothesis": result["advice"]["hypothesis"] == result["baseline_advice"]["hypothesis"]}
        except AdviceError as error:
            result["advice"] = None
            result["model_status"] = "unavailable_or_invalid"
            result["model_error"] = str(error)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, http.client.HTTPException):
            result["advice"] = None
            result["model_status"] = "unavailable_or_invalid"
            result["model_error"] = "runtime_or_protocol_failure"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-model", action="store_true")
    parser.add_argument("--direct", action="store_true", help="Experimental direct-response control")
    args = parser.parse_args(argv)
    if args.direct and not args.local_model:
        parser.error("--direct requires --local-model")
    try:
        if os.geteuid() == 0:
            raise ValueError("Run as an unprivileged user")
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("Oversized evidence")
        result = assess(parse(raw), args.local_model, thinking=not args.direct)
    except (ValueError, TypeError, RecursionError, OSError):
        print("ERROR: diagnostic evidence refused", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return int(result["model_status"] == "unavailable_or_invalid")


if __name__ == "__main__":
    sys.exit(main())
