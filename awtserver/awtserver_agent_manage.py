"""Optional Awtserver Agent management with separate verified OMV core lifecycle."""
from __future__ import annotations

import argparse
import json
import os
import platform
from pathlib import Path
import stat
import subprocess
import sys

import awtserver
import awtserver_agent_pilot as pilot
import awtserver_agent_native_status as native
import awtserver_agent_systemd_status as systemd_status

ACTIONS = {"install": "install", "update": "update", "reinstall": "reinstall",
           "enable": "start", "disable": "stop", "uninstall": "uninstall"}
CONFIG = Path("/etc/awtserver-agent")
COMPONENTS = {
    "monitor": ("awtserver-agent-monitor.service", "awtserver-agent-monitor.timer"),
    "docker_observer": ("awtserver-docker-observer.service", "awtserver-docker-observer.timer"),
    "notifications": ("awtserver-notify.service", "awtserver-notify.timer"),
    "history_publication": ("awtserver-history-publisher.service", "awtserver-history-publisher.timer"),
    "remote_mcp": ("awtserver-mcp.service",),
    "investigation": ("awtserver-investigation.service", "awtserver-investigation.timer"),
}
POLICIES = {
    "monitor": "scheduled-observation.json",
    "notifications": "notification-sources.json",
    "history_publication": "history-publication.json",
    "local_investigation": "service-investigation.json",
    "systemd_selection": "systemd-observation.json",
    "backup_schedule": "aio-schedule-observation.json",
}
REFUSALS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def present(path):
    # Metadata only, never read a transport enrollment, token or private DB.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    return "present" if stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022 else "review_required"


def unit_status(unit):
    fields = ("Id", "LoadState", "ActiveState", "UnitFileState", "Result")
    result = {"load": "unknown", "active": "unknown", "enabled": "unknown", "result": "unknown"}
    if unit not in {u for names in COMPONENTS.values() for u in names}:
        raise ValueError("Unknown agent unit")
    try:
        proc = subprocess.run(["/usr/bin/systemctl", "--system", "--no-pager", "--no-ask-password",
                               "show", "--property=" + ",".join(fields), "--", unit],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, timeout=3, check=False,
                              env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        rows = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        if rows.get("Id") != unit or rows.get("LoadState") not in ("loaded", "not-found", "masked", "error"):
            return result
        result["load"] = rows["LoadState"]
        for key, prop, allowed in (
            ("active", "ActiveState", ("active", "inactive", "failed", "activating", "deactivating", "reloading", "maintenance", "refreshing")),
            ("enabled", "UnitFileState", ("enabled", "disabled", "static", "masked", "enabled-runtime", "linked", "indirect", "generated", "transient")),
            ("result", "Result", systemd_status.services.diagnostics.UNIT_RESULTS)):
            if rows.get(prop) in allowed:
                result[key] = rows[prop]
    except REFUSALS:
        pass
    return result


def is_omv_target():
    info = awtserver.parse_os_release()
    return (awtserver.omv_present() and platform.machine() == "x86_64"
            and info.get("ID") == "debian" and info.get("VERSION_ID") == "12")


def omv_backend():
    try:
        import awtserver_agent_omv_manage as backend
    except ModuleNotFoundError as error:
        if error.name != "awtserver_agent_omv_manage":
            raise
        raise ValueError("Update the command package before OMV core management") from error
    return backend


def status():
    components = {name: {unit: unit_status(unit) for unit in units}
                  for name, units in COMPONENTS.items()}
    if os.path.lexists(pilot.CODE):
        try:
            pilot.verify_program(pilot.CODE)
            pilot.verify_state()
            installation = "verified_program_and_state"
        except REFUSALS:
            installation = "present_unverified"
    elif os.path.lexists(pilot.retained_path()):
        installation = "retained_state_receipt_present"
    elif os.path.lexists(pilot.STATE):
        installation = "state_present_without_program"
    else:
        installation = "not_installed"
    if any(os.path.lexists(path) for path in pilot.update_paths()):
        installation = "interrupted_update_review_required"
    return {"monitor_installation": installation, "components": components,
            "policy_files": {name: present(CONFIG / filename) for name, filename in POLICIES.items()},
            "local_investigation": "separately_provisioned_candidate",
            "lifecycle_scope": ("verified OMV notification/observer core"
                                if is_omv_target() else "monitor-only disposable Debian 13 VM"),
            "independent_mcp_and_legacy_monitor_unchanged": is_omv_target(),
            "policy_presence_is_not_enrollment_verified": True,
            "service_state_is_not_application_health": True,
            "production_authorized": False, "execution_authorized": False}


def plan(action, *, vm_only=False):
    if not vm_only and is_omv_target() and action in ("plan", "install", "enable", "disable", "uninstall"):
        return omv_backend().preview(action)
    if action not in ("plan", "configure", *ACTIONS):
        raise ValueError("Unknown agent action")
    result = {"action": action, "apply": False, "target": "disposable Debian 13 VM only",
              "managed_component": "monitor", "production_authorized": False,
              "preserves_history": True, "other_components_unchanged": True}
    if action in ("install", "reinstall"):
        result["timer_enabled_after_action"] = False
        result["requires_retained_receipt"] = action == "reinstall"
    elif action == "update":
        result["requires_stopped_disabled_monitor"] = True
    elif action == "enable":
        result["requires_successful_live_observation"] = True
    elif action == "uninstall":
        result["retains_account_state_and_config"] = True
        result["removes_verified_monitor_code_and_units_only"] = True
    elif action == "configure":
        result["configuration"] = {
            "aio": "legacy AIO monitor; explicit source required",
            "systemd": "standalone selected systemd units; no AIO dependency",
            "existing_different_policy": "refused; review local enrollment separately",
            "configuration_does_not_start_timer": True}
    return result


def configuration(mode, units):
    if mode == "aio" and not units:
        return {"scheduled-observation.json": {"schema_version": 1, "checks": []}}
    if mode == "systemd":
        selected = {"schema_version": 1, "units": units}
        systemd_status.validate_selection(selected)
        return {"systemd-observation.json": selected,
                "scheduled-observation.json": {"schema_version": 2, "legacy_aio": False, "checks": ["systemd"]}}
    raise ValueError("Choose aio without units or systemd with 1-8 exact units")


def configure(mode, units, *, confirmed=False):
    pilot.apply_guard(confirmed)
    desired = configuration(mode, units)
    with pilot.lifecycle_lock():
        marker = pilot.require_installed()
        if marker["format"] != 2:
            raise ValueError("Update monitor before configuration")
        pilot.require_stopped()
        pilot.trusted_directory(CONFIG.parent)
        if os.path.lexists(CONFIG):
            pilot.trusted_directory(CONFIG)
            if stat.S_IMODE(CONFIG.stat().st_mode) & 0o005 != 0o005:
                raise ValueError("Policy directory not readable by monitor")
        # Preflight all existing files before any write; never overwrite a
        # different policy, even if it is otherwise valid.
        pending = []
        for name, value in desired.items():
            path = CONFIG / name
            if os.path.lexists(path):
                if native.read_snapshot_data(path) != value:
                    raise ValueError("Existing different monitor policy; preserve for review")
                if path.stat().st_mode & 0o004 != 0o004:
                    raise ValueError("Existing policy not readable by monitor")
            else:
                pending.append((path, value))
        if not os.path.lexists(CONFIG):
            CONFIG.mkdir(mode=0o755)
            CONFIG.chmod(0o755)
            pilot.sync_directory(CONFIG.parent)
        pilot.trusted_directory(CONFIG)
        for path, value in pending:
            pilot.create_file(path, (json.dumps(value, sort_keys=True) + "\n").encode("ascii"))
            pilot.sync_directory(CONFIG)
        for name, value in desired.items():
            if native.read_snapshot_data(CONFIG / name) != value:
                raise ValueError("Configuration verification failed")
        pilot.require_stopped()
    return {"configuration": "verified", "mode": mode, "timer_started": False}


def developer_main(argv=None):
    parser = argparse.ArgumentParser(prog="awtserver agent", description=__doc__)
    parser.add_argument("action", nargs="?", default="status", choices=("status", "plan", "configure", "model-mode", *ACTIONS))
    parser.add_argument("--component", choices=("monitor", "investigation", "history", "mcp", "legacy"), default="monitor")
    parser.add_argument("--policy-file", type=Path)
    parser.add_argument("--model-mode", choices=("off", "direct"))
    parser.add_argument("--expected-policy-sha256")
    parser.add_argument("--mode", choices=("aio", "systemd"))
    parser.add_argument("--unit", action="append", default=[])
    parser.add_argument("--apply", action="store_true")
    confirmation = parser.add_mutually_exclusive_group()
    confirmation.add_argument("--confirm-vm", action="store_true")
    confirmation.add_argument("--confirm-omv", action="store_true")
    args = parser.parse_args(argv)
    if args.confirm_omv and (not args.apply or args.component not in ("monitor", "mcp", "legacy")
                             or args.action not in ("install", "enable", "disable", "uninstall")):
        parser.error("OMV confirmation requires explicit local lifecycle apply")
    if args.action != "configure" and (args.mode is not None or args.unit):
        parser.error("Configuration arguments require configure")
    if args.apply and args.action in ("status", "plan"):
        parser.error("Read-only command cannot apply changes")
    try:
        if args.action == "model-mode":
            if (args.component!="investigation" or args.model_mode is None or args.policy_file is not None
                    or (args.apply != (args.expected_policy_sha256 is not None))):
                raise ValueError("Use investigation model-mode preview; apply requires reviewed policy digest")
            from awtserver_agent_components import model_mode_plan, switch_model_mode
            result=(switch_model_mode(args.model_mode,args.expected_policy_sha256,confirmed=args.confirm_vm)
                    if args.apply else model_mode_plan(args.model_mode))
            print(json.dumps(result,indent=2,sort_keys=True))
            return 0
        if args.model_mode is not None or args.expected_policy_sha256 is not None:
            raise ValueError("Model mode arguments require model-mode action")
        if args.component in ("mcp", "legacy") and args.action != "status":
            if (args.confirm_vm or args.policy_file is not None or args.mode is not None
                    or args.unit or not (is_omv_target() or args.confirm_omv)):
                raise ValueError("Optional existing services are OMV-only")
            backend = omv_backend()
            result = (backend.optional_apply(args.component, args.action, confirmed=args.confirm_omv)
                      if args.apply else backend.optional_preview(args.component, args.action))
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.component != "monitor" and args.action != "status":
            from awtserver_agent_components import preview, apply
            if args.mode is not None or args.unit or (args.policy_file is not None and args.action != "configure"):
                raise ValueError("Use component-specific reviewed policy file")
            result = (apply(args.component, args.action, confirmed=args.confirm_vm, source=args.policy_file)
                      if args.apply else preview(args.component, args.action))
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.policy_file is not None:
            if (args.action != "install" or args.confirm_vm
                    or not (args.confirm_omv or is_omv_target())):
                raise ValueError("Policy file applies only to optional components or fresh OMV install")
        if args.action == "status":
            result = status()
        elif (args.action in ("install", "enable", "disable", "uninstall")
              and (args.confirm_omv or (is_omv_target() and not args.confirm_vm))):
            backend = omv_backend()
            if args.policy_file is not None:
                if not args.apply or not args.confirm_omv:
                    raise ValueError("Fresh install requires explicit OMV apply")
                result = backend.apply(args.action, confirmed=True, source=args.policy_file)
            else:
                result = (backend.apply(args.action, confirmed=args.confirm_omv)
                          if args.apply else backend.preview(args.action))
        elif args.action == "configure":
            if args.mode is None:
                if args.apply or args.unit:
                    raise ValueError("Explicit configuration mode required")
                result = plan("configure")
            elif args.apply:
                result = configure(args.mode, args.unit, confirmed=args.confirm_vm)
            else:
                result = {**plan("configure"), "proposed_policy": configuration(args.mode, args.unit)}
        elif not args.apply or args.action == "plan":
            result = plan(args.action, vm_only=args.confirm_vm)
        else:
            return pilot.main([ACTIONS[args.action], "--apply", *(["--confirm-vm"] if args.confirm_vm else [])])
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except REFUSALS:
        print("ERROR: agent management refused; inspect exact installed state and policies", file=sys.stderr)
        return 1


USER_ACTIONS = ("status", "install", "enable", "disable", "uninstall")
ACTION_TEXT = {
    "install": "Install or verify Agent monitoring",
    "enable": "Enable Agent monitoring and existing optional services",
    "disable": "Disable Agent monitoring and remote access",
    "uninstall": "Remove monitoring programs; keep enrollment and history",
}


def status_text(report):
    components = report["components"]
    rows = []
    for label, key in (("Notifications", "notifications"),
                       ("Docker monitoring", "docker_observer"),
                       ("MCP service", "remote_mcp"),
                       ("Legacy monitor", "monitor")):
        units = components[key]
        timer = list(units.values())[-1]
        service = list(units.values())[0]
        if all(u["load"] == "not-found" for u in units.values()):
            value = "Not installed"
        elif any(u["load"] != "loaded" for u in units.values()):
            value = "Check required"
        elif timer["active"] == "failed" or service["result"] not in ("success", "unknown"):
            value = "Failed"
        elif timer["active"] == "active" and timer["enabled"] == "enabled":
            value = "Running" if key == "remote_mcp" else "Enabled"
        elif timer["active"] == "inactive" and timer["enabled"] == "disabled":
            value = "Disabled"
        else:
            value = "Check required"
        rows.append(f"{label}: {value}")
    return "Awtserver Agent\n" + "\n".join(rows)


def action_text(action):
    if action not in ACTION_TEXT:
        raise ValueError("Unknown Agent action")
    return ACTION_TEXT[action] + "?"


def execute(action):
    """Called only after one local interactive confirmation."""
    if action not in ACTION_TEXT:
        raise ValueError("Unknown Agent action")
    if os.geteuid() != 0:
        raise ValueError("Run with sudo.")
    if not is_omv_target():
        raise ValueError("Agent lifecycle requires the supported Debian 12 OMV host.")
    backend = omv_backend()
    result = backend.manage(action)
    return {
        "adopted": "Agent installation verified.",
        "installed_disabled": "Agent installed. Select Enable to start monitoring.",
        "reinstalled_disabled": "Agent reinstalled. Select Enable to start monitoring.",
        "enabled": "Agent enabled.",
        "disabled": "Agent disabled.",
        "uninstalled": "Agent removed. History and enrollment retained.",
        "already_uninstalled": "Agent already removed. History and enrollment retained.",
    }[result["outcome"]]


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    # Preserve exact old core-only behavior for existing scripts.
    if (len(args) == 3 and args[0] in ACTION_TEXT
            and set(args[1:]) == {"--apply", "--confirm-omv"}):
        return developer_main(args)
    parser = argparse.ArgumentParser(prog="awtserver agent", description="Manage Agent monitoring.")
    parser.add_argument("action", nargs="?", default="status", choices=USER_ACTIONS)
    parser.add_argument("--json", action="store_true", help="Machine-readable status")
    opts = parser.parse_args(args)
    if opts.json and opts.action != "status":
        parser.error("--json is for status")
    try:
        if opts.action == "status":
            report = status()
            print(json.dumps(report, indent=2, sort_keys=True) if opts.json else status_text(report))
            return 0
        if os.geteuid() != 0:
            raise ValueError("Run with sudo.")
        if not is_omv_target():
            raise ValueError("Agent lifecycle requires the supported Debian 12 OMV host.")
        if not sys.stdin.isatty():
            raise ValueError("Run from an interactive terminal to confirm.")
        if input(action_text(opts.action) + " [y/N] ").strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 0
        print(execute(opts.action))
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 1
    except ValueError as error:
        print("Agent: " + str(error), file=sys.stderr)
        return 1
    except REFUSALS:
        print("Agent operation failed. Check status before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
