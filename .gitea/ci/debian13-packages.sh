#!/usr/bin/env bash
set -euo pipefail
test -f /.dockerenv
test ! -S /var/run/docker.sock
test ! -e /etc/gitea-runner
test "$(id -u)" -eq 0
test "$(id -u nobody)" -ne 0

test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"
test "$(git remote get-url origin)" = "$SERVER_URL/$REPOSITORY.git"

python3 - <<'PY'
import sys
sys.path.insert(0, "awtserver")
from awtserver import PROFILES, packages_for
from subprocess import run
from pathlib import Path
assert Path("/etc/os-release").read_text().find("VERSION_ID=\"13\"") >= 0
for name in sorted(PROFILES):
    packages = packages_for([name])
    print(f"Checking profile {name}: {packages}", flush=True)
    run(["apt-get", "--simulate", "--no-remove", "install", *packages], check=True)
PY
