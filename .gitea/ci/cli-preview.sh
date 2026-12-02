#!/usr/bin/env bash
set -euo pipefail
bash -n install.sh
python3 -m py_compile awtserver/awtserver awtserver/awtserver.py awtserver/awtserver_cron.py awtserver/awtserver_tui.py awtserver/awtserver_docs.py awtserver/awtserver_installer.py awtserver/awtserver_storage.py awtserver/awtserver_snapraid.py awtserver/awtserver_backup.py awtserver/awtserver_monitor.py awtserver/awtserver_schedule_review.py migration/debian/feature_probe.py migration/debian/host_tui_sandbox_test.py tests/test_awtserver*.py
python3 -m py_compile awtserver/awtserver_agent.py awtserver/awtserver_agent_incidents.py awtserver/awtserver_agent_pilot.py awtserver/awtserver_agent_readonly.py
python3 awtserver/awtserver_agent_readonly.py get_capabilities
python3 awtserver/awtserver_agent_pilot.py plan
python3 awtserver/awtserver_agent_pilot.py install
if python3 awtserver/awtserver_agent_pilot.py install --apply --confirm-vm; then
    printf 'ERROR: unprivileged pilot install unexpectedly allowed\n' >&2
    false
fi
python3 awtserver/awtserver_agent.py plan
python3 awtserver/awtserver_agent_incidents.py schedule --now 120 --due 100 --deadline 120 --active no
python3 awtserver/awtserver docs
python3 awtserver/awtserver docs remote-apps
python3 awtserver/awtserver docs snapraid
python3 awtserver/awtserver schedules review --min-gap 60
python3 awtserver/awtserver storage tools
python3 awtserver/awtserver snapraid plan
python3 awtserver/awtserver monitor stats
python3 awtserver/awtserver installer
python3 awtserver/awtserver agent status
python3 awtserver/awtserver agent status --json
if python3 awtserver/awtserver agent install; then
    printf 'ERROR: unprivileged agent install unexpectedly allowed\n' >&2
    false
fi
python3 awtserver/awtserver.py profiles
python3 awtserver/awtserver.py plan
python3 awtserver/awtserver.py install --profiles base storage
