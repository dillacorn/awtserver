#!/usr/bin/env python3
"""Read-only inspection of an independently installed optional Forgejo MCP stack."""
import argparse
import json
import re
import subprocess
import sys


class InspectionError(RuntimeError):
    pass


def docker(*args):
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True,
                                check=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        # Do not print daemon output or private deployment details.
        raise InspectionError("Docker inspection failed") from None
    return result.stdout


FORMAT = '\n'.join((
    '{{json .Id}}',
    '{{json (index .Config.Labels "com.docker.compose.project")}}',
    '{{json (index .Config.Labels "com.docker.compose.service")}}',
    '{{json .State.Running}}',
    '{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}',
    '{{json .HostConfig.PortBindings}}',
    '{{json .HostConfig.NetworkMode}}',
))


def inspect_service(project, service, run=docker):
    ids = run("ps", "-aq", "--no-trunc",
              "--filter", f"label=com.docker.compose.project={project}",
              "--filter", f"label=com.docker.compose.service={service}").split()
    if not ids:
        return None
    if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{64}", ids[0]):
        raise InspectionError("Ambiguous or invalid Compose service identity")
    try:
        ident, actual_project, actual_service, running, health, ports, network = (
            json.loads(line) for line in
            run("inspect", "--type", "container", "--format", FORMAT, ids[0]).splitlines()
        )
    except (ValueError, TypeError):
        raise InspectionError("Unexpected Docker inspection response") from None
    if (ident, actual_project, actual_service) != (ids[0], project, service):
        raise InspectionError("Compose identity changed during inspection")
    if type(running) is not bool or health not in (None, "healthy", "starting", "unhealthy"):
        raise InspectionError("Unexpected Docker service state")
    if ports is not None and not isinstance(ports, dict):
        raise InspectionError("Unexpected Docker port configuration")
    if not isinstance(network, str):
        raise InspectionError("Unexpected Docker network configuration")
    return running, health, bool(ports and any(ports.values())), network == "host"


def status(forgejo_project, forgejo_service, mcp_project, mcp_service, run=docker):
    app = inspect_service(forgejo_project, forgejo_service, run)
    if app is None or not app[0]:
        return "SKIP: Forgejo absent or stopped", 0
    mcp = inspect_service(mcp_project, mcp_service, run)
    if mcp is None:
        return "SKIP: optional MCP absent", 0
    if not mcp[0]:
        return "SKIP: optional MCP stopped; unchanged", 0
    if mcp[2] or mcp[3]:
        return "WARNING: MCP has published ports or host networking; review privately", 1
    if mcp[1] in ("starting", "unhealthy"):
        return "WARNING: MCP health is not ready", 1
    if mcp[1] is None:
        return "MCP running; no Docker health check configured", 0
    return "MCP running; Docker health check healthy", 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forgejo-project", default="forgejo")
    parser.add_argument("--forgejo-service", default="forgejo")
    parser.add_argument("--mcp-project", default="forgejo-mcp")
    parser.add_argument("--mcp-service", default="forgejo-mcp")
    args = parser.parse_args()
    names = (args.forgejo_project, args.forgejo_service, args.mcp_project, args.mcp_service)
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) for name in names):
        parser.error("Invalid Compose project or service name")
    if names[:2] == names[2:]:
        parser.error("Forgejo and MCP must identify different services")
    try:
        message, code = status(*names)
    except InspectionError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
