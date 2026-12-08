#!/usr/bin/env bash
set -euo pipefail
test -f /.dockerenv
test ! -S /var/run/docker.sock
test ! -e /etc/gitea-runner
test "$(id -u)" -eq 0
test "$(id -u nobody)" -ne 0

test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"
test "$(git remote get-url origin)" = "$SERVER_URL/$REPOSITORY.git"

docker-compose version | grep -E 'v?2\.'

work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/repo"
git archive HEAD | tar -x -C "$work/repo"
chown -R nobody:nogroup "$work"

runuser -u nobody -- env AWTSERVER_SANDBOX_TEST=1 AWTSERVER_TUI_TEST_MODE=1 PYTHONDONTWRITEBYTECODE=1 bash -c 'cd "$1" && test "$(id -u)" -ne 0 && python3 -m unittest discover -s tests -v && bash .forgejo/ci/cli-preview.sh' bash "$work/repo"

# Actual Linux socket credentials and worker/ledger transport with synthetic advice.
python3 -I -B tests/service_broker_acceptance.py --ci

# Root-owned approval receipts only; all systemd mutations mocked, no host unit access.
python3 -I -B tests/recovery_receipt_acceptance.py -v
# Compile/import the real VM fixture without invoking any systemd operations.
python3 -I -B tests/recovery_vm_acceptance.py --help
python3 -I -B tests/agent_vm_acceptance.py --help
python3 -I -B tests/pilot_migration_vm_acceptance.py --help
python3 -I -B tests/notification_timer_vm_acceptance.py --help
python3 -I -B tests/lifecycle_history_vm_acceptance.py --help
python3 -I -B awtserver/awtserver_agent_inference_enrollment_vm.py plan

# This test uses PATH-local mock docker, tailscale, ip and iptables commands.
python3 -m unittest discover -s tests -p 'test_tailscale_dns_rescue.py' -v

python3 -m py_compile migration/debian/inventory.py migration/debian/review.py migration/debian/native_audit.py migration/debian/jobs_audit.py tests/test_debian_migration_*.py
python3 migration/debian/inventory.py --help
python3 migration/debian/review.py --help
python3 -c 'import sys; sys.path.insert(0, "migration/debian"); import native_audit, jobs_audit'

python3 -m py_compile docker/privacy/extend_amutorrent_media.py
printf 'services:\n  amutorrent:\n    image: busybox\n' > /tmp/amutorrent-base.yml
docker-compose -f /tmp/amutorrent-base.yml -f docker/privacy/compose.amutorrent-media.yml config --quiet

python3 -m py_compile docker/privacy/setup_prowlarr_access.py
printf 'services:\n  gluetun:\n    image: busybox\n' > /tmp/prowlarr-privacy-stub.yml
docker-compose -f /tmp/prowlarr-privacy-stub.yml -f docker/privacy/compose.prowlarr-access.yml config --quiet
printf 'services:\n  nginx:\n    image: nginx:alpine\n' > /tmp/prowlarr-pihole-stub.yml
docker-compose -f /tmp/prowlarr-pihole-stub.yml -f docker/pihole/compose.prowlarr.yml config --quiet

python3 -m py_compile docker/privacy/extend_transmission_music.py
printf 'services:\n  transmission:\n    image: busybox\n' > /tmp/transmission-base.yml
docker-compose -f /tmp/transmission-base.yml -f docker/privacy/compose.transmission-music.yml config --quiet

python3 -m py_compile docker/watchtower/*.py docker/privacy/migrate_trawl.py tests/watchtower_fork_*.py
docker-compose -f docker/watchtower/compose.yml config --quiet
systemd-analyze calendar '*-*-* 05:00:00 America/New_York'
systemd-analyze verify --man=no docs/agent/systemd/awtserver-agent-monitor.service docs/agent/systemd/awtserver-agent-monitor.timer
systemd-analyze calendar '*-*-* *:00/5:00'
systemd-analyze verify --man=no docs/agent/systemd/awtserver-docker-observer.service docs/agent/systemd/awtserver-docker-observer.timer
systemd-analyze calendar '*-*-* *:00/2:00'
systemd-analyze verify --man=no docs/agent/systemd/awtserver-notify.service docs/agent/systemd/awtserver-notify.timer
systemd-analyze calendar '*-*-* *:*:45'
systemd-analyze verify --man=no docs/agent/systemd/awtserver-history-publisher.service docs/agent/systemd/awtserver-history-publisher.timer
systemd-analyze calendar '*-*-* *:00/5:30'
systemd-analyze verify --man=no docs/agent/systemd/awtserver-investigation.service docs/agent/systemd/awtserver-investigation.timer
systemd-analyze calendar '*-*-* *:00/15:15'

bash -n docker/engine-upgrade-recovery/install.sh
bash -n docker/pihole/dns-guard/install.sh
bash -n docker/pihole/dns-guard/omv-pihole-tailscale-dns-guard
bash -n docker/pihole/tailscale-dns-rescue.sh
docker/pihole/dns-guard/install.sh --check
python3 -m py_compile docker/engine-upgrade-recovery/*.py
apt-config -c docker/engine-upgrade-recovery/90-omv-docker-upgrade-recovery dump | grep -F 'DPkg::Pre-Install-Pkgs:: "/usr/local/libexec/omv-docker-upgrade-recovery snapshot";'
docker/engine-upgrade-recovery/install.sh --check

# Render examples with synthetic values; never start services.
FORGEJO_DOMAIN=forgejo.example-tailnet.ts.net FORGEJO_DB_PASSWORD=ci-placeholder FORGEJO_SECRET_KEY=ci-placeholder FORGEJO_INTERNAL_TOKEN=ci-placeholder docker-compose --env-file docker/forgejo/.env.example -f docker/forgejo/compose.yml config --quiet
FORGEJO_DOMAIN=forgejo.example-tailnet.ts.net FORGEJO_DB_PASSWORD=ci-placeholder FORGEJO_SECRET_KEY=ci-placeholder FORGEJO_INTERNAL_TOKEN=ci-placeholder docker-compose --env-file docker/forgejo/.env.example -f docker/forgejo/compose.yml -f docker/forgejo/compose.local-webapps.yml config --quiet
bash -n docker/tailscale-certs/renew.sh
