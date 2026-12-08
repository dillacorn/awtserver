#!/usr/bin/env bash
set -euo pipefail
test -f /.dockerenv
test ! -S /var/run/docker.sock
test ! -e /etc/gitea-runner
test "$(id -u)" -eq 0
test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"
test "$(git remote get-url origin)" = "$SERVER_URL/$REPOSITORY.git"

# The optional SDK is installed in an isolated CI environment only.
# Do not install it in the host Python or share the monitor's account.
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/repo"
git -c tar.umask=0022 archive HEAD | tar -x -C "$work/repo"
chown -R nobody:nogroup "$work"
runuser -u nobody -- env -i PATH=/usr/bin:/bin HOME="$work" \
    PYTHONDONTWRITEBYTECODE=1 PIP_CONFIG_FILE=/dev/null \
    bash -c '
        set -euo pipefail
        cd "$1"
        python3 -m venv venv
        timeout 120s venv/bin/python -B repo/.forgejo/ci/mcp-wheel-audit.py
        mkdir wheels
        venv/bin/python -m pip --isolated download --disable-pip-version-check \
            --no-cache-dir --only-binary=:all: --no-deps --require-hashes --index-url https://pypi.org/simple \
            -r repo/docs/agent/requirements-mcp-debian12.txt -d wheels
        sha256sum wheels/*.whl
        venv/bin/python -m pip --isolated install --disable-pip-version-check \
            --no-index --find-links wheels --only-binary=:all: --no-deps --require-hashes \
            -r repo/docs/agent/requirements-mcp-debian12.txt
        venv/bin/python -m pip check
        venv/bin/python -m py_compile repo/awtserver/awtserver_agent_mcp.py
        timeout 60s venv/bin/python -B repo/tests/mcp_stdio_acceptance.py
    ' bash "$work"
