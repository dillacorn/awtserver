#!/usr/bin/env bash
set -euo pipefail
test -f /.dockerenv
test ! -S /var/run/docker.sock
test ! -e /etc/gitea-runner
test "$(id -u)" -eq 0
test "$(id -u nobody)" -ne 0

test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"
test "$(git remote get-url origin)" = "$SERVER_URL/$REPOSITORY.git"

. /etc/os-release
test "$VERSION_ID" = 12
python3 --version
mkdir -p /etc/openmediavault

work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/repo"
git archive HEAD | tar -x -C "$work/repo"
chown -R nobody:nogroup "$work"

runuser -u nobody -- env AWTSERVER_SANDBOX_TEST=1 AWTSERVER_TUI_TEST_MODE=1 PYTHONDONTWRITEBYTECODE=1 bash -c 'cd "$1" && test "$(id -u)" -ne 0 && python3 -m unittest discover -s tests -v && python3 -B migration/debian/host_tui_sandbox_test.py' bash "$work/repo"

# This test uses PATH-local mock docker, tailscale, ip and iptables commands.
python3 -m unittest discover -s tests -p 'test_tailscale_dns_rescue.py' -v

bash -n docker/engine-upgrade-recovery/install.sh
bash -n docker/pihole/dns-guard/install.sh
bash -n docker/pihole/dns-guard/omv-pihole-tailscale-dns-guard
bash -n docker/pihole/tailscale-dns-rescue.sh
docker/pihole/dns-guard/install.sh --check
python3 -m py_compile docker/engine-upgrade-recovery/*.py
apt-config -c docker/engine-upgrade-recovery/90-omv-docker-upgrade-recovery dump | grep -F 'DPkg::Pre-Install-Pkgs:: "/usr/local/libexec/omv-docker-upgrade-recovery snapshot";'
docker/engine-upgrade-recovery/install.sh --check

python3 -B awtserver/awtserver installer install --apply
python3 -B /usr/local/bin/awtserver version
python3 -B - <<'PY'
from pathlib import Path
import shutil
import tempfile
import sys
sys.path.insert(0, "awtserver")
import awtserver_installer as manager
with tempfile.TemporaryDirectory(prefix="awtserver-update-ci-") as tmp:
    src = Path(tmp)
    for rel in manager.file_list():
        file = src / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(manager.source_file(manager.ROOT, rel), file)
    doc = src / "docs/quick/android-auto.md"
    doc.write_text(doc.read_text() + "\nUpdated revision in disposable CI.\n")
    assert manager.update(src, revision="ci-update")
    assert not manager.update(src, revision="ci-update")
    assert manager.checked_install()["revision"] == "ci-update"
PY
python3 -B /usr/local/bin/awtserver version
python3 -B /usr/local/bin/awtserver docs android-auto >/dev/null
python3 -B /usr/local/bin/awtserver doctor >/dev/null
python3 -B /usr/local/bin/awtserver uninstall
test ! -e /opt/awtserver
test ! -L /usr/local/bin/awtserver
test -d /etc/openmediavault
