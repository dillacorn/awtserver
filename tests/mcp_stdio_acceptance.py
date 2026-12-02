"""Actual SDK stdio acceptance, run only in a disposable test environment."""
import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "awtserver"))

import awtserver_agent_mcp as adapter
import awtserver_agent_readonly as readonly


def synthetic_observation():
    raw = (
        b"[2026-01-02 03:45:06] snapraid-aio-script.sh: WARN: "
        b"'The array is NOT fully synced. Stopping the script.'\n"
    )
    value = readonly.incidents.inspect_aio_log(raw)
    return {**value, "source": "aio_log_file", "observation_state": "review_required",
            "tail_limited": False, "bytes_examined": len(raw),
            "source_size_bytes": len(raw), "source_mtime_epoch": 1000,
            "raw_secret": "never export"}


async def check_client():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    for mode in ("fixture", "unavailable"):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(Path(__file__).resolve()), "--fixture-child", mode],
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {"get_capabilities", "observe_snapraid", "observe_snapraid_status", "observe_root_storage", "observe_docker_status", "observe_systemd_status", "observe_aio_schedule", "observe_system_resources", "observe_incident_history"}
                assert all(tool.input_schema == {
                    "type": "object", "properties": {}, "additionalProperties": False
                } for tool in tools)
                assert all(tool.annotations.read_only_hint is True for tool in tools)
                caps = await session.call_tool("get_capabilities", {})
                assert not caps.is_error
                assert caps.structured_content["repair_available"] is False
                obs = await session.call_tool("observe_snapraid", {})
                result = obs.structured_content
                assert json.loads(obs.content[0].text) == result
                assert result["execution_authorized"] is False
                assert result["incident_closure_authorized"] is False
                assert result["live_state_verified"] is False
                assert "never export" not in str(obs)
                if mode == "fixture":
                    assert not obs.is_error
                    assert result["observation_state"] == "review_required"
                    assert result["last_reported_failure"]["event"] == "prior_sync_blocked"
                else:
                    assert obs.is_error
                    assert result["observation_state"] == "source_unavailable"
                    assert "private sentinel" not in str(obs)
                native = await session.call_tool("observe_snapraid_status", {})
                assert native.structured_content["execution_authorized"] is False
                assert native.structured_content["live_state_verified"] is False
                if mode == "fixture":
                    assert not native.is_error
                    assert native.structured_content["observation_state"] == "status_reported_only"
                else:
                    assert native.is_error
                    assert native.structured_content["observation_state"] == "source_unavailable"
                storage = await session.call_tool("observe_root_storage", {})
                report = storage.structured_content
                assert report["execution_authorized"] is False
                assert report["enrolled_policy"] is False
                assert report["incident_closure_authorized"] is False
                assert "device" not in report and "mount_id" not in report
                if mode == "fixture":
                    assert not storage.is_error
                    assert report["observation_state"] == "capacity_observed"
                    assert report["bytes"]["used_percent"] == 93
                    assert report["pressure"] == ["capacity"]
                    assert report["namespace_read_only"] is True
                    assert report["host_root_write_state_verified"] is False
                    assert report["host_root_identity_verified"] is False
                else:
                    assert storage.is_error
                    assert report["observation_state"] == "source_unavailable"
                    assert "private sentinel" not in str(storage)
                docker = await session.call_tool("observe_docker_status", {})
                report = docker.structured_content
                assert report["execution_authorized"] is False
                assert report["application_health_verified"] is False
                if mode == "fixture":
                    assert not docker.is_error
                    assert report["observation_state"] == "review_required"
                    assert report["containers"][0]["name"] == "example"
                    assert report["containers"][0]["health"] == "unhealthy"
                else:
                    assert docker.is_error
                    assert report["observation_state"] == "source_unavailable"
                systemd = await session.call_tool("observe_systemd_status", {})
                report = systemd.structured_content
                assert report["execution_authorized"] is False
                assert report["application_health_verified"] is False
                if mode == "fixture":
                    assert not systemd.is_error
                    assert report["observation_state"] == "review_required"
                    assert report["units"][0]["result"] == "oom-kill"
                    assert report["coverage_complete"] is True
                else:
                    assert systemd.is_error
                    assert report["observation_state"] == "source_unavailable"
                schedule = await session.call_tool("observe_aio_schedule", {})
                report = schedule.structured_content
                assert report["execution_authorized"] is False
                assert report["native_success_verified"] is False
                if mode == "fixture":
                    assert not schedule.is_error
                    assert report["window_state"] == "overdue_no_reported_completion"
                else:
                    assert schedule.is_error
                    assert report["observation_state"] == "source_unavailable"
                resources = await session.call_tool("observe_system_resources", {})
                assert resources.structured_content["execution_authorized"] is False
                assert resources.structured_content["cgroup_limits_verified"] is False
                if mode == "fixture":
                    assert not resources.is_error
                    assert resources.structured_content["memory_available_bytes"] == 409600
                    assert resources.structured_content["load_average"] == [1.25, 0.5, 0.25]
                else:
                    assert resources.is_error
                    assert resources.structured_content["observation_state"] == "source_unavailable"
                history = await session.call_tool("observe_incident_history", {})
                assert history.structured_content["execution_authorized"] is False
                assert history.structured_content["live_state_verified"] is False
                if mode == "fixture":
                    assert not history.is_error
                    assert history.structured_content["observation_state"] == "historical_snapshot"
                    assert history.structured_content["correlations"] == [{
                        "event_id": "b"*32, "incident_id": "a"*32,
                        "basis": "same_unit_observed_window", "identity_verified": False}]
                    assert history.structured_content["delivery_verified"] is False
                else:
                    assert history.is_error
                    assert history.structured_content["observation_state"] == "source_unavailable"
                    assert "private sentinel" not in str(history)
                assert (await session.call_tool("observe_incident_history", {})).is_error
                assert (await session.call_tool("observe_incident_history", {"path": "/etc/shadow"})).is_error
                assert (await session.call_tool("observe_system_resources", {})).is_error
                assert (await session.call_tool("observe_aio_schedule", {})).is_error
                assert (await session.call_tool("observe_systemd_status", {})).is_error
                assert (await session.call_tool("observe_docker_status", {})).is_error
                assert (await session.call_tool("observe_root_storage", {})).is_error
                assert (await session.call_tool("observe_snapraid_status", {})).is_error
                limited = await session.call_tool("observe_snapraid", {})
                assert limited.is_error
                assert limited.structured_content is None
                assert "rate limited" in limited.content[0].text
                for name, args in (("shell", {}), ("observe_snapraid", {"path": "/etc/shadow"}), ("observe_root_storage", {"path": "/etc/shadow"}), ("observe_docker_status", {"path": "/etc/shadow"}), ("observe_systemd_status", {"unit": "/etc/shadow"}), ("observe_aio_schedule", {"path": "/etc/shadow"}), ("observe_system_resources", {"path": "/etc/shadow"})):
                    denied = await session.call_tool(name, args)
                    assert denied.is_error
                    assert denied.structured_content is None
                    assert "/etc/shadow" not in str(denied)
    print("PASS: actual MCP stdio handshake, discovery, success, unavailable source, and refusal")


if __name__ == "__main__":
    assert os.geteuid() != 0
    if len(sys.argv) == 3 and sys.argv[1] == "--fixture-child":
        mode = sys.argv[2]
        sys.argv[:] = [sys.argv[0]]
        if mode == "fixture":
            snapshot = readonly.native.summarize_capture({
                "captured_at_epoch": int(readonly.native.time.time()),
                "capture_complete": True, "status_exit": 0,
                "status_output": "SnapRAID status report:\nNo sync is in progress.\nNo error detected.\n",
            })
            stats = SimpleNamespace(f_blocks=218, f_bfree=26, f_bavail=15,
                                    f_frsize=4096, f_files=100, f_ffree=60,
                                    f_favail=60, f_flag=0)
            docker_snapshot = dict(schema_version=1, captured_at_epoch=int(readonly.native.time.time()),
                                   containers=[dict(name="example", state="running", health="unhealthy",
                                                    exit_code=0, restart_count=0, oom_killed=False,
                                                    compose_project=None, compose_service=None)])
            resource_fixture = {"/proc/meminfo": b"MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
                                "/proc/loadavg": b"1.25 0.50 0.25 1/100 1234\n",
                                "/proc/uptime": b"123.45 234.56\n"}
            stamp = int(readonly.time.time())
            history_fixtures = {
                readonly.HISTORY_SERVICE: dict(schema_version=1, captured_at_epoch=stamp, more=False,
                    entries=[dict(incident_id="a"*32, unit="example.service", dependency_unit=None,
                    first_seen=stamp-100, last_seen=stamp-1, active_seen=None, latest_state="failed",
                    latest_result="exit-code", investigation="not_reserved", claim_evidence=None,
                    advice=None, completed_at=None)]),
                readonly.HISTORY_ALERTS: dict(schema_version=1, captured_at_epoch=stamp, more=False,
                    entries=[dict(event_id="b"*32, kind="unit_failed", target="example.service",
                    observed_at=stamp-50, delivery_state="submitted")]),
            }
            # Patch only the storage sampling primitives, not the MCP response.
            with patch.object(readonly.storage, "bounded_read", side_effect=lambda path, limit: resource_fixture[path]), \
                    patch.object(readonly.storage, "identity", return_value=(10, "8:2", "ext4", True)), \
                    patch.object(readonly.storage.os, "fstatvfs", return_value=stats), \
                    patch.object(readonly.incidents, "observe_aio_file", side_effect=synthetic_observation), \
                    patch.object(readonly.native, "read_snapshot", return_value=snapshot), \
                    patch.object(readonly.native, "read_snapshot_data", side_effect=lambda path, **kwargs: history_fixtures[path]), \
                    patch.object(readonly.docker_status, "read_snapshot", return_value=docker_snapshot), \
                    patch.object(readonly.systemd_status, "read_selection", return_value=("example.service",)), \
                    patch.object(readonly.systemd_status.services, "read_unit", return_value={"ActiveState": "failed", "Result": "oom-kill"}), \
                    patch.object(readonly.backup_status, "read_selection", return_value=dict(schema_version=1, timezone="UTC", daily_time="01:30", grace_seconds=60)), \
                    patch.object(readonly.backup_status, "latest_window", return_value=(1767400000, 1767400060, __import__("zoneinfo").ZoneInfo("UTC"))):
                sys.exit(adapter.main())
        if mode == "unavailable":
            with patch.object(readonly.storage, "bounded_read", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.storage, "identity", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.incidents, "observe_aio_file", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.native, "read_snapshot", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.native, "read_snapshot_data", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.docker_status, "read_snapshot", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.systemd_status, "read_selection", side_effect=OSError("private sentinel")), \
                    patch.object(readonly.backup_status, "read_selection", side_effect=OSError("private sentinel")):
                sys.exit(adapter.main())
        raise ValueError("Unknown fixture")
    assert len(sys.argv) == 1
    with patch.object(adapter.pwd, "getpwnam") as account:
        account.return_value.pw_uid = os.geteuid()
        try:
            adapter.build_server()
        except ValueError:
            pass
        else:
            raise AssertionError("Ledger owner was allowed")
    asyncio.run(asyncio.wait_for(check_client(), timeout=45))
