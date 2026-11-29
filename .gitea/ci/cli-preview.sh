#!/usr/bin/env bash
set -euo pipefail
bash -n install.sh
python3 -m py_compile awtserver/awtserver awtserver/awtserver.py awtserver/awtserver_cron.py awtserver/awtserver_tui.py awtserver/awtserver_docs.py awtserver/awtserver_installer.py awtserver/awtserver_storage.py awtserver/awtserver_snapraid.py awtserver/awtserver_backup.py awtserver/awtserver_monitor.py awtserver/awtserver_schedule_review.py migration/debian/feature_probe.py migration/debian/host_tui_sandbox_test.py tests/test_awtserver*.py
python3 awtserver/awtserver docs
python3 awtserver/awtserver docs remote-apps
python3 awtserver/awtserver docs snapraid
python3 awtserver/awtserver schedules review --min-gap 60
python3 awtserver/awtserver storage tools
python3 awtserver/awtserver snapraid plan
python3 awtserver/awtserver monitor stats
python3 awtserver/awtserver installer
python3 awtserver/awtserver.py profiles
python3 awtserver/awtserver.py plan
python3 awtserver/awtserver.py install --profiles base storage
