"""Optional local MCP stdio adapter, not a network service.

Requires the separately installed, reviewed MCP SDK. No HTTP listener,
authentication provisioning, ledger access, arbitrary subprocess tools or repair authority.
"""
from __future__ import annotations

import asyncio
from importlib.metadata import version
import json
import os
import pwd
import sys
import time

import awtserver_agent_readonly as readonly

SDK_VERSION = "2.3.0"
OBSERVE_INTERVAL = 5.0
TOOLS = {
    "get_capabilities": "List the implemented observation-only capabilities and limitations.",
    "observe_snapraid": "Read a bounded current AIO log summary. Not proof of parity, native exit status or recovery.",
    "observe_snapraid_status": "Read the last operator-published native status snapshot with freshness. Never runs SnapRAID or verifies live parity.",
    "observe_root_storage": "Observe visible root capacity and inode pressure. Namespace read-only state is separate; host root identity and write state are unverified. Preview thresholds only; no repair authority.",
    "observe_docker_status": "Read a fixed sanitized Docker status snapshot with age, container state and reported health. No live Docker access or repair authority.",
    "observe_systemd_status": "Read status and reported results of locally selected systemd services only. No unit selection, logs, or repair authority.",
    "observe_system_resources": "Read bounded aggregate CPU count, one-second CPU utilization, load averages, memory, swap and uptime from visible procfs. No process details, cgroup limit verification or repair authority.",
    "observe_incident_history": "Read optional fixed published historical incident and alert summaries. No private ledger access, live verification or repair authority.",
    "observe_aio_schedule": "Compare bounded AIO log completion and failure reports against the locally declared daily schedule. Does not verify backup success or job activity.",
}


def require_identity():
    uid = os.geteuid()
    if uid == 0:
        raise ValueError("MCP adapter must run unprivileged")
    for account in ("awtserver-agent", "awtserver-notify", "awtserver-investigation"):
        try:
            owner = pwd.getpwnam(account).pw_uid
        except KeyError:
            continue
        if uid == owner:
            raise ValueError("MCP adapter must not use a private ledger owner")


def build_server():
    require_identity()
    if version("mcp") != SDK_VERSION:
        raise ValueError("Unsupported MCP SDK version")
    import mcp.types as types
    from mcp.server import Server

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=description,
                       input_schema={"type": "object", "properties": {},
                                     "additionalProperties": False},
                       annotations=types.ToolAnnotations(
                           read_only_hint=True, destructive_hint=False,
                           open_world_hint=False))
            for name, description in TOOLS.items()
        ])

    next_observe = {}

    async def call_tool(ctx, params):
        try:
            require_identity()
            args = {} if params.arguments is None else params.arguments
            # The collector is synchronous and bounded; no await between
            # admission and execution. Rate limit per server process, not a
            # substitute for the tunnel's concurrency/resource limits.
            if params.name in ("observe_snapraid", "observe_snapraid_status", "observe_root_storage", "observe_docker_status", "observe_systemd_status", "observe_aio_schedule", "observe_system_resources", "observe_incident_history") and type(args) is dict and not args:
                now = time.monotonic()
                if now < next_observe.get(params.name, 0.0):
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="Observation rate limited; retry after five seconds")],
                        is_error=True)
                next_observe[params.name] = now + OBSERVE_INTERVAL
            result = readonly.dispatch(params.name, args)
        except (ValueError, TypeError, OSError):
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="Diagnostic request refused")],
                is_error=True)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, sort_keys=True))],
            structured_content=result,
            is_error=result.get("observation_state") == "source_unavailable")

    return Server("awtserver-agent", on_list_tools=list_tools, on_call_tool=call_tool)


async def serve():
    server = build_server()
    from mcp.server.stdio import stdio_server
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    try:
        require_identity()
        if len(sys.argv) != 1:
            raise ValueError("No command-line arguments supported")
        sys.stdout.reconfigure(line_buffering=True)
        asyncio.run(serve())
    except (ValueError, ImportError, OSError):
        print("ERROR: local MCP adapter unavailable or refused", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
