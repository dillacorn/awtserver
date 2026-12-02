"""Local lifecycle for the OMV notification and Docker observation core.

Fresh enrollment requires explicit operator-selected container names and a
separately supplied private ntfy policy. No tunnel registration or remote
execution. Preserve independent MCP/legacy services and retained state.
"""
from __future__ import annotations

import getpass
import grp
import json
import os
import pwd
import stat
import sys
import tempfile
import time

import awtserver_agent_notification_rollout as r

ACTIONS = ("install", "enable", "disable", "uninstall")
PROGRAMS = (
    ("sender", r.sender.INSTALL, 0o755),
    ("observer", r.observer.INSTALL, 0o700),
)
UNITS = (*r.OBSERVER_UNITS, *r.NEW_UNITS)
FRESH = r.Path("/opt/awtserver-agent-enrollment")


def preview(action):
    if action not in (*ACTIONS, "plan"):
        raise ValueError("Unsupported OMV core action")
    return {"action": action, "apply": False,
            "target": "Debian 12 x86_64 OpenMediaVault",
            "scope": "notification and Docker observer core",
            "fresh_enrollment_supported": True,
            "fresh_install_requires_explicit_policy_file": True,
            "preserves_history_accounts_and_policies": True,
            "independent_mcp_and_legacy_monitor_unchanged": True,
            "docker_mcp_snapshot_stales_when_disabled": True,
            "requires_verified_enrollment_or_fresh_install": True}


def fresh_policy(source):
    """Only explicit nonsecret Docker selection; no transport credentials."""
    if source is None:
        raise ValueError("Fresh install requires --policy-file")
    value = source if type(source) is dict else r.native.read_snapshot_data(source, limit=65536)
    if type(value) is not dict or set(value) != {"schema_version", "containers", "expected_running"}:
        raise ValueError("Invalid core enrollment selection")
    selected = r.collector.validate_selection(
        {"schema_version": value["schema_version"], "containers": value["containers"]})
    expected = value["expected_running"]
    r.sender.queue.validate_docker_selection(expected, {})
    if not set(expected) <= set(selected):
        raise ValueError("Expected-running selection must be enrolled")
    policy = r.sender.validate_sources({
        "schema_version": 2, "root": True, "resources": True,
        "aio": False, "systemd": False,
        "docker": {"expected_running": sorted(expected), "maintenance_until_epoch": {}},
    })
    return selected, policy


def fresh_preflight():
    verify_absent()
    paths = (FRESH, r.STAGE, r.sender.STATE, r.collector.DIRECTORY,
             r.observer.NOTIFY_INPUT, r.sender.POLL_POLICY.parent,
             r.Path("/opt/awtserver-mcp"))
    for path in paths:
        r.pilot.trusted_directory(path.parent)
        if os.path.lexists(path):
            raise ValueError("Existing enrollment or foreign path; no automatic reuse")
    for kind, path, mode in PROGRAMS:
        for suffix in (".rollout-original", ".rollout-next", ".rollout-candidate"):
            if os.path.lexists(r.side(path, suffix)):
                raise ValueError("Existing rollout artifact")
    for name in (r.sender.ACCOUNT, r.observer.ACCOUNT):
        for lookup in (pwd.getpwnam, grp.getgrnam):
            try:
                lookup(name)
            except KeyError:
                continue
            raise ValueError("Existing dedicated user/group; no automatic reuse")


def create_directory(path, uid, gid, mode):
    r.pilot.trusted_directory(path.parent)
    path.mkdir(mode=mode)
    os.chown(path, uid, gid)
    path.chmod(mode)
    r.identities.exact_directory(path, uid, gid, mode)
    r.pilot.sync_directory(path.parent)


def fresh_enrolled():
    r.identities.exact_directory(FRESH, 0, 0, 0o700)
    if {p.name for p in FRESH.iterdir()} != {"plan.json", "sender", "observer", "units", "notification-sources.json"}:
        raise ValueError("Incomplete or unexpected fresh enrollment")
    report = json.loads(r.pilot.trusted_bytes(FRESH / "plan.json"),
                        object_pairs_hook=r.native._unique_pairs)
    fields = {"format", "sender_uid", "sender_gid", "connector_uid", "connector_gid",
              "selection_sha256", "state_identity", "files", "plan_sha256"}
    if (type(report) is not dict or set(report) != fields or report["format"] != 2
            or r.pilot.digest(r.encode({k:v for k,v in report.items() if k!="plan_sha256"}))
            != report["plan_sha256"]):
        raise ValueError("Invalid fresh enrollment receipt")
    if os.path.lexists(r.STAGE):
        raise ValueError("Conflicting historical rollout")
    _, gid = r.current_identities(report)
    r.identities.exact_directory(r.collector.PRIVATE, 0, 0, 0o700)
    r.identities.exact_directory(r.collector.CONFIG, 0, 0, 0o700)
    r.identities.exact_directory(r.observer.NOTIFY_INPUT, 0, gid, 0o750)
    r.identities.exact_directory(r.sender.POLL_POLICY.parent, 0, 0, 0o755)
    if any(r.collector.CONFIG.iterdir()):
        raise ValueError("Unexpected Docker configuration")
    info = r.collector.SELECTION.lstat()
    if (not stat.S_ISREG(info.st_mode) or
            (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_nlink) != (0, 0, 0o600, 1)):
        raise ValueError("Docker selection permissions changed")
    selected = r.collector.read_selection()
    if r.pilot.digest(r.encode(list(selected))) != report["selection_sha256"]:
        raise ValueError("Docker selection changed")
    raw = r.pilot.trusted_bytes(r.sender.POLL_POLICY)
    r.verify_policy(raw, gid)
    policy = r.sender.validate_sources(json.loads(raw))
    if not set(policy["docker"]["expected_running"]) <= set(selected):
        raise ValueError("Expected-running selection changed")
    data = r.retained_payload(FRESH, report)
    if data["notification-sources.json"] != raw:
        raise ValueError("Enrolled notification policy changed")
    return report, data


def fresh_install(source):
    selected, policy = fresh_policy(source)
    data = r.candidate()
    data["notification-sources.json"] = r.encode(policy)
    fresh_preflight()
    # Reserve the receipt directory first. Interrupted work is preserved and
    # cannot be mistaken for a fresh or verified installation.
    create_directory(FRESH, 0, 0, 0o700)
    for kind in ("sender", "observer", "units"):
        create_directory(FRESH / kind, 0, 0, 0o700)
    for name, raw in data.items():
        r.pilot.create_file(FRESH / name, raw)
    for kind in ("sender", "observer", "units"):
        r.pilot.sync_directory(FRESH / kind)
    r.pilot.sync_directory(FRESH)
    for name in (r.sender.ACCOUNT, r.observer.ACCOUNT):
        r.pilot.run("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
                    "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", name)
    uid, gid = r.identities.dedicated_identity(r.sender.ACCOUNT)
    mcp_uid, mcp_gid = r.identities.dedicated_identity(r.observer.ACCOUNT)
    if uid == mcp_uid or gid == mcp_gid:
        raise ValueError("Dedicated identities overlap")
    create_directory(r.sender.STATE, uid, gid, 0o700)
    create_directory(r.collector.DIRECTORY, 0, mcp_gid, 0o750)
    create_directory(r.collector.PRIVATE, 0, 0, 0o700)
    create_directory(r.collector.CONFIG, 0, 0, 0o700)
    create_directory(r.observer.NOTIFY_INPUT, 0, gid, 0o750)
    create_directory(r.sender.POLL_POLICY.parent, 0, 0, 0o755)
    r.pilot.create_file(r.collector.SELECTION, r.encode(
        {"schema_version": 1, "containers": list(selected)}))
    r.collector.SELECTION.chmod(0o600)
    r.pilot.sync_directory(r.collector.PRIVATE)
    r.protected_policy(r.sender.POLL_POLICY, data["notification-sources.json"], gid)
    install(data, "retained")
    info = r.sender.STATE.stat()
    report = {"format": 2, "sender_uid": uid, "sender_gid": gid,
              "connector_uid": mcp_uid, "connector_gid": mcp_gid,
              "selection_sha256": r.pilot.digest(r.encode(list(selected))),
              "state_identity": [info.st_dev, info.st_ino],
              "files": {name:r.pilot.digest(raw) for name,raw in sorted(data.items())}}
    report["plan_sha256"] = r.pilot.digest(r.encode(report))
    r.pilot.create_file(FRESH / "plan.json", r.encode(report))
    r.pilot.sync_directory(FRESH)
    fresh_enrolled()
    return "installed_disabled"


def enrolled():
    if os.path.lexists(FRESH):
        return fresh_enrolled()
    # Read only the fixed root-owned receipt; never a credential or ledger.
    receipt = json.loads(r.pilot.trusted_bytes(r.STAGE / "plan.json"))
    digest = receipt["plan_sha256"]
    report, data = r.staged_plan(digest, retained=True)
    for marker in (r.STARTED, r.COMPLETED, r.ACTIVATION, r.ACTIVATED):
        r.require_marker(marker, digest)
    if any(os.path.lexists(r.STAGE / name)
           for name in (r.RESTORED, r.EARLY_RESTORED, r.EARLY_VERIFIED)):
        raise ValueError("Existing recovery requires review")
    if r.blob(r.pilot.trusted_bytes(r.STAGE / r.OLD_UNIT)) != r.PINS["units"][r.OBSERVER_UNITS[0]]:
        raise ValueError("Original observer fragment backup changed")
    for kind, path, mode in PROGRAMS:
        r.verify_inventory(r.side(path, ".rollout-original"), r.PINS[kind], mode)
        if any(os.path.lexists(r.side(path, suffix))
               for suffix in (".rollout-next", ".rollout-candidate")):
            raise ValueError("Interrupted program replacement")
    if os.path.lexists(r.side(r.UNIT_DIR / r.OBSERVER_UNITS[0], ".rollout-next")):
        raise ValueError("Interrupted unit replacement")
    _, gid = r.current_identities(report)
    r.verify_policy(data["notification-sources.json"], gid)
    r.identities.exact_directory(r.observer.NOTIFY_INPUT, 0, gid, 0o750)
    if r.pilot.digest(r.encode(list(r.collector.read_selection()))) != report["selection_sha256"]:
        raise ValueError("Docker selection changed")
    return report, data


def verify_installed(data):
    for kind, path, mode in PROGRAMS:
        r.verified_new(path, kind, data, mode)
    for unit in UNITS:
        r.checked_unit(unit, data["units/" + unit])


def verify_absent():
    paths = r.pilot.run("/usr/bin/systemd-analyze", "unit-paths").splitlines()
    if not paths or any(not r.Path(path).is_absolute() for path in paths):
        raise ValueError("Invalid systemd lookup paths")
    for _, path, _ in PROGRAMS:
        r.pilot.trusted_directory(path.parent)
        if os.path.lexists(path):
            raise ValueError("Existing program path")
    for unit in UNITS:
        row = r.unit_info(unit)
        if (row.get("LoadState") != "not-found" or row.get("ActiveState") != "inactive"
                or row.get("FragmentPath") or row.get("DropInPaths") or row.get("UnitFileState")
                or any(os.path.lexists(r.Path(path) / name) for path in paths
                       for name in (unit, unit + ".d"))):
            raise ValueError("Existing or ambiguous unit")


def layout(data):
    present = [os.path.lexists(path) for _, path, _ in PROGRAMS]
    present.extend(os.path.lexists(r.UNIT_DIR / unit) for unit in UNITS)
    if all(present):
        verify_installed(data)
        return "installed"
    if not any(present):
        verify_absent()
        return "retained"
    raise ValueError("Partial installation; preserve evidence, do not retry blindly")


def timer_state(unit, data):
    row = r.checked_unit(unit, data["units/" + unit])
    state = (row.get("UnitFileState"), row.get("ActiveState"))
    if state not in (("enabled", "active"), ("enabled", "inactive"), ("disabled", "inactive")):
        raise ValueError("Unexpected timer state")
    if not r.no_pending_job(unit):
        raise ValueError("Timer operation pending")
    return state


def install(data, state):
    if state == "installed":
        return "adopted"
    # Retained stage and original programs already verified. No new policy,
    # account, transport credential, history or other service is created.
    verify_absent()
    for kind, path, mode in PROGRAMS:
        r.prepare_code(path, kind, data, mode)
    for unit in UNITS:
        r.pilot.create_file(r.UNIT_DIR / unit, data["units/" + unit])
    r.pilot.sync_directory(r.UNIT_DIR)
    r.pilot.run("/usr/bin/systemd-analyze", "verify", "--man=no",
                *(str(r.UNIT_DIR / unit) for unit in UNITS))
    r.ctl("daemon-reload")
    verify_installed(data)
    for service, timer in (r.OBSERVER_UNITS, r.NEW_UNITS):
        r.stopped_timer(timer, data["units/" + timer], "disabled")
        r.wait_idle(service, data["units/" + service], 5)
    return "reinstalled_disabled"


def enable(report, data):
    # Check both timers before any mutation. Start the data producer first;
    # an unavailable input never enables a previously disabled sender.
    observer_state = timer_state(r.OBSERVER_UNITS[1], data)
    notify_state = timer_state(r.NEW_UNITS[1], data)
    if report.get("format") == 2:
        uid, gid = r.current_identities(report)
        # Refuse missing or invalid locally configured transport before any
        # timer is changed. The credential is read only by the sender UID.
        r.validate_transport(uid, gid)
    if observer_state != ("enabled", "active"):
        r.wait_idle(r.OBSERVER_UNITS[0], data["units/" + r.OBSERVER_UNITS[0]], 55, allow_failed=True)
        r.ctl("start", "--", r.OBSERVER_UNITS[0])
        row = r.checked_unit(r.OBSERVER_UNITS[0], data["units/" + r.OBSERVER_UNITS[0]])
        if row.get("Result") != "success" or row.get("ExecMainStatus") != "0":
            raise ValueError("Docker observer smoke failed")
        r.ctl("enable", "--now", "--", r.OBSERVER_UNITS[1])
    if report.get("format") == 2:
        verify_installed(data)
        r.validate_input(report, data["notification-sources.json"])
    else:
        r.verify_cutover(report, data)
    if notify_state != ("enabled", "active"):
        r.wait_idle(r.NEW_UNITS[0], data["units/" + r.NEW_UNITS[0]], 100, allow_failed=True)
        r.ctl("enable", "--now", "--", r.NEW_UNITS[1])
    for timer in (r.OBSERVER_UNITS[1], r.NEW_UNITS[1]):
        if timer_state(timer, data) != ("enabled", "active"):
            raise ValueError("Timer activation unverified")


def disable(data):
    # Preflight both before stopping either. Never terminate a running worker
    # or reset an ambiguous notification delivery claim.
    for timer in (r.OBSERVER_UNITS[1], r.NEW_UNITS[1]):
        timer_state(timer, data)
    r.pause_verified(data)
    service, timer = r.OBSERVER_UNITS
    r.ctl("disable", "--now", "--", timer)
    r.stopped_timer(timer, data["units/" + timer], "disabled")
    r.wait_idle(service, data["units/" + service], 55, allow_failed=True)


def uninstall(data):
    disable(data)
    verify_installed(data)
    for service, timer in (r.OBSERVER_UNITS, r.NEW_UNITS):
        r.stopped_timer(timer, data["units/" + timer], "disabled")
        r.wait_idle(service, data["units/" + service], 5, allow_failed=True)
    # Stage retains all reviewed candidate bytes. Remove only exact verified
    # program files and unit fragments; partial removal refuses future apply.
    for kind, path, _ in PROGRAMS:
        for name in data:
            if name.startswith(kind + "/"):
                (path / name.split("/", 1)[1]).unlink()
        path.rmdir()
        r.pilot.sync_directory(path.parent)
    for unit in UNITS:
        (r.UNIT_DIR / unit).unlink()
    r.pilot.sync_directory(r.UNIT_DIR)
    r.ctl("daemon-reload")
    verify_absent()


def apply(action, *, confirmed=False, source=None):
    if action not in ACTIONS:
        raise ValueError("Unsupported OMV core action")
    if source is not None and action != "install":
        raise ValueError("Enrollment policy is only for fresh install")
    r.guard(confirmed)
    with r.pilot.lifecycle_lock():
        if source is not None:
            outcome = fresh_install(source)
        else:
            report, data = enrolled()
            state = layout(data)
            if action == "install":
                outcome = install(data, state)
            elif state == "retained":
                if action != "uninstall":
                    raise ValueError("Install retained core first")
                outcome = "already_uninstalled"
            elif action == "enable":
                enable(report, data)
                outcome = "enabled"
            elif action == "disable":
                disable(data)
                outcome = "disabled"
            else:
                uninstall(data)
                outcome = "uninstalled"
        return {"action": action, "outcome": outcome,
                "scope": "notification and Docker observer core",
                "independent_mcp_and_legacy_monitor_unchanged": True,
                "state_and_enrollment_preserved": True,
                "delivery_verified": False, "execution_authorized": False}

# Internal controls for independently enrolled Agent services.
# Never inspect a tunnel's credential, environment or ExecStart.
OPTIONAL = {"mcp": ("awtserver-mcp.service",),
            "legacy": (r.pilot.SERVICE, r.pilot.TIMER)}
OPTIONAL_ACTIONS = ("enable", "disable")


def optional_preview(component, action):
    if component not in OPTIONAL or action not in OPTIONAL_ACTIONS:
        raise ValueError("Unsupported optional lifecycle action")
    return {"component": component, "action": action, "apply": False,
            "units": list(OPTIONAL[component]), "existing_enrollment_required": True,
            "preserves_credentials_code_and_state": True,
            "changes_core_timers": False}


def optional_info(component, unit):
    if component not in OPTIONAL or unit not in OPTIONAL[component]:
        raise ValueError("Unknown optional unit")
    fields = ("Id", "Names", "LoadState", "FragmentPath", "DropInPaths",
              "NeedDaemonReload", "ActiveState", "SubState", "UnitFileState",
              "MainPID", "Result", "ExecMainStatus", "User", "Group",
              "ProtectHome", "ProtectSystem", "NoNewPrivileges")
    output = r.pilot.run("/usr/bin/systemctl", "show", "--property=" + ",".join(fields),
                         "--", unit)
    row = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    fragment = r.UNIT_DIR / unit
    r.pilot.trusted_directory(fragment.parent)
    info = fragment.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or info.st_nlink != 1
            or row.get("Id") != unit or row.get("Names") != unit
            or row.get("LoadState") != "loaded"
            or row.get("FragmentPath") != str(fragment)
            or row.get("DropInPaths") != "" or row.get("NeedDaemonReload") != "no"):
        raise ValueError("Unexpected optional unit identity")
    if unit.endswith(".service"):
        account = "awtserver-mcp" if component == "mcp" else r.pilot.ACCOUNT
        if (row.get("User") != account or row.get("Group") != account
                or row.get("ProtectHome") != "yes" or row.get("ProtectSystem") != "strict"
                or row.get("NoNewPrivileges") != "yes"):
            raise ValueError("Unexpected optional service sandbox")
    return row


def optional_no_job(component, unit):
    if component not in OPTIONAL or unit not in OPTIONAL[component]:
        raise ValueError("Unknown optional unit")
    obj = "/org/freedesktop/systemd1/unit/" + unit.replace("-", "_2d").replace(".", "_2e")
    raw = r.pilot.run("/usr/bin/busctl", "--system", "--no-pager", "--timeout=5s",
                      "get-property", "org.freedesktop.systemd1", obj,
                      "org.freedesktop.systemd1.Unit", "Job")
    return raw in (f'(uo) 0 "{obj}"\n', '(uo) 0 "/"\n')


def optional_state(component, unit):
    row = optional_info(component, unit)
    if not optional_no_job(component, unit):
        raise ValueError("Optional unit job pending")
    return row


def optional_preflight(component):
    if component == "legacy":
        r.pilot.require_installed()
        r.identities.dedicated_identity(r.pilot.ACCOUNT)
    elif component == "mcp":
        r.identities.dedicated_identity("awtserver-mcp")
        base = r.Path("/opt/awtserver-mcp")
        r.pilot.trusted_directory(base)
        # The exact loaded fragment and dedicated account are checked below.
        # Do not assume a deployment-specific launcher filename.
    else:
        raise ValueError("Unknown optional component")
    return {unit: optional_state(component, unit) for unit in OPTIONAL[component]}


def wait_legacy_idle():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        row = optional_info("legacy", r.pilot.SERVICE)
        if (row.get("ActiveState") in ("inactive", "failed") and row.get("MainPID") == "0"
                and optional_no_job("legacy", r.pilot.SERVICE)
                and optional_info("legacy", r.pilot.SERVICE) == row):
            return
        time.sleep(0.5)
    raise ValueError("Legacy monitor did not quiesce; do not interrupt it")


def optional_apply(component, action, *, confirmed=False):
    result = optional_preview(component, action)
    r.guard(confirmed)
    with r.pilot.lifecycle_lock():
        rows = optional_preflight(component)
        target = OPTIONAL[component][-1]
        state = (rows[target].get("UnitFileState"), rows[target].get("ActiveState"))
        if state not in (("enabled", "active"), ("enabled", "inactive"),
                         ("disabled", "inactive"), ("enabled", "failed"), ("disabled", "failed")):
            raise ValueError("Unexpected optional target state")
        if action == "enable":
            if state != ("enabled", "active"):
                if component == "legacy":
                    wait_legacy_idle()
                    r.ctl("start", "--", r.pilot.SERVICE)
                    row = optional_state(component, r.pilot.SERVICE)
                    if row.get("Result") != "success" or row.get("ExecMainStatus") != "0":
                        raise ValueError("Legacy observation smoke failed")
                r.ctl("enable", "--now", "--", target)
            expected = ("enabled", "active")
        else:
            if state != ("disabled", "inactive"):
                r.ctl("disable", "--now", "--", target)
            if component == "legacy":
                wait_legacy_idle()
            expected = ("disabled", "inactive")
        row = optional_state(component, target)
        if (row.get("UnitFileState"), row.get("ActiveState")) != expected:
            raise ValueError("Optional component final state unverified")
        if component == "mcp" and action == "enable" and row.get("SubState") != "running":
            raise ValueError("MCP process not running")
        return {**result, "apply": True, "outcome": "enabled" if action=="enable" else "disabled",
                "remote_connectivity_verified": False, "execution_authorized": False}

def installed_optional():
    """Only already installed, fixed Agent units; never register a tunnel."""
    present = []
    for component, units in OPTIONAL.items():
        # Detect a partial layout as well as a complete existing installation.
        if any(os.path.lexists(r.UNIT_DIR / unit) for unit in units):
            optional_preflight(component)
            present.append(component)
    return present


def read_container_selection():
    """Read names and states only from the local Docker daemon."""
    inventory = r.collector.inventory
    r.pilot.trusted_directory(r.Path("/run"))
    with tempfile.TemporaryDirectory(prefix="awtserver-selection-", dir="/run") as tmp:
        raw = inventory.docker("ps", "-a", "--format", '[{{json .Names}},{{json .State}}]',
                               deadline=time.monotonic()+15, config=r.Path(tmp))
    rows = [inventory.parse(line) for line in raw.splitlines()]
    if any(type(row) is not list or len(row)!=2 or not r.docker.valid_name(row[0])
           or row[1] not in ("running", "exited", "created", "restarting", "paused", "dead", "removing")
           for row in rows):
        raise ValueError("Docker inventory unavailable")
    names = [row[0] for row in rows]
    r.collector.validate_selection({"schema_version":1, "containers":names})
    running = sorted(row[0] for row in rows if row[1]=="running")
    if not running:
        raise ValueError("Start at least one container before enrolling Docker monitoring.")
    print("Running containers to monitor:")
    print("\n".join(running))
    skip = input("Exclude any running containers (comma-separated, Enter for none): ").strip()
    excluded = [name.strip() for name in skip.split(",")] if skip else []
    if len(set(excluded)) != len(excluded) or not set(excluded) <= set(running):
        raise ValueError("Unknown container exclusion")
    value = {"schema_version":1, "containers":names,
             "expected_running": sorted(set(running)-set(excluded))}
    fresh_policy(value)
    return value


def transport_setup():
    host = input("Private ntfy hostname (without https://): ").strip()
    topic = input("ntfy topic: ").strip()
    token = getpass.getpass("ntfy publish token (Enter for private tailnet access): ")
    if token:
        value = {"schema_version":1, "host":host, "topic":topic, "token":token}
    else:
        if input("Is this endpoint restricted to your private tailnet? [y/N] ").strip().lower() not in ("y","yes"):
            raise ValueError("Private ntfy access is required")
        value = {"schema_version":2, "host":host, "topic":topic, "access":"private_tailnet"}
    r.sender.ntfy.validate_policy(value)
    return value


def needs_setup():
    return (not os.path.lexists(FRESH) and not os.path.lexists(r.STAGE)) or (
        os.path.lexists(FRESH) and not os.path.lexists(r.sender.ntfy.POLICY))


def guided_install():
    r.guard(True)
    if not sys.stdin.isatty():
        raise ValueError("Fresh setup requires an interactive terminal.")
    with r.pilot.lifecycle_lock():
        fresh = not os.path.lexists(FRESH) and not os.path.lexists(r.STAGE)
        if fresh:
            fresh_preflight()
            selected = read_container_selection()
        else:
            report, data = enrolled()
            if layout(data) != "installed":
                raise ValueError("Reinstall the retained core before setting up ntfy.")
        if os.path.lexists(r.sender.ntfy.POLICY):
            raise ValueError("Existing ntfy enrollment; preserve it.")
        transport = transport_setup()
        outcome = fresh_install(selected) if fresh else "adopted"
        uid,gid = r.identities.dedicated_identity(r.sender.ACCOUNT)
        r.protected_policy(r.sender.ntfy.POLICY, r.encode(transport), gid)
        r.validate_transport(uid,gid)
        return {"outcome":outcome}


def manage(action):
    r.guard(True)
    if action == "install" and needs_setup():
        return guided_install()
    optional = installed_optional() if action in ("enable","disable","uninstall") else []
    # Core lifecycle verifies exact enrollment and program before changing it.
    result = apply(action, confirmed=True)
    if action in ("enable","disable","uninstall"):
        for component in optional:
            optional_apply(component, "enable" if action=="enable" else "disable", confirmed=True)
    return result
