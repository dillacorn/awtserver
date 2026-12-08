"""Offline checks for Forgejo's optional Tailscale/LAN integration."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "docker/forgejo"
RENEW = ROOT / "docker/tailscale-certs/renew.sh"


class ForgejoIntegrationTests(unittest.TestCase):
    def test_serve_is_private_and_uses_local_http(self):
        config = json.loads((SERVICE / "config/serve.json").read_text())
        domain = "${TS_CERT_DOMAIN}:443"
        self.assertEqual(config["TCP"], {"443": {"HTTPS": True}})
        self.assertEqual(config["AllowFunnel"], {domain: False})
        self.assertEqual(config["Web"][domain]["Handlers"], {
            "/": {"Proxy": "http://127.0.0.1:3000"}})

    def test_secret_example_contains_no_credentials(self):
        env = dict(line.split("=", 1) for line in
                   (SERVICE / ".env.example").read_text().splitlines()
                   if line and not line.startswith("#"))
        for key in ("FORGEJO_DB_PASSWORD", "FORGEJO_SECRET_KEY", "FORGEJO_INTERNAL_TOKEN"):
            self.assertEqual(env[key], "")
        self.assertEqual(env["FORGEJO_ACTIONS_ENABLED"], "false")
        self.assertIn("/.env", (SERVICE / ".gitignore").read_text().splitlines())

    def test_https_only_and_controlled_updates(self):
        compose = (SERVICE / "compose.yml").read_text()
        self.assertIn("codeberg.org/forgejo/forgejo:17.0.2", compose)
        self.assertIn('FORGEJO__server__DISABLE_SSH: "true"', compose)
        self.assertIn("./config/openssh.down:/etc/s6/openssh/down:ro", compose)
        self.assertTrue((SERVICE / "config/openssh.down").is_file())
        self.assertEqual(compose.count('com.centurylinklabs.watchtower.enable: "false"'), 3)
        self.assertNotIn("ports:", compose)

    def renewal(self, mount, service="forgejo"):
        # Exercise the real renewal functions with fake Docker/Tailscale calls.
        source = RENEW.read_text().rsplit('main "$@"', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            host_dir = Path(tmp) / "host"
            service_dir = Path(tmp) / service
            code = source + r'''
HOST_CERT_DIR="$1"
SERVICE_CERT_DIR[$SERVICE]="$2"
DRY_RUN=1
# No real command may write to disk or contact a daemon.
tailscale() {
    [[ "$1" == status ]] || return 97
    printf '%s\n' '{"Self":{"DNSName":"host.example-tailnet.ts.net."}}'
}
docker() {
    if [[ "$1" == inspect && "$2" == "tailscale-$SERVICE" ]]; then
        if [[ "${3:-}" == --format ]]; then
            printf '%s\n' "$MOUNT"
        fi
    elif [[ "$1" == inspect && "$2" == -f ]]; then
        printf 'true\n'
    elif [[ "$1 $2 $3 $4" == "exec tailscale-$SERVICE tailscale status" ]]; then
        printf '{"Self":{"DNSName":"%s.example-tailnet.ts.net."}}\n' "$SERVICE"
    else
        return 97
    fi
}
renew_host_cert
renew_service_cert "$SERVICE"
'''
            result = subprocess.run(["bash", "-c", code, "test-renew", str(host_dir),
                                     str(service_dir)], text=True, capture_output=True,
                                    env=dict(os.environ, MOUNT=mount, SERVICE=service), check=False)
            self.assertFalse(host_dir.exists())
            self.assertFalse(service_dir.exists())
            return result

    def test_retired_certificate_service_is_not_enrolled(self):
        source = RENEW.read_text()
        self.assertNotIn('[gitea]', source)
        self.assertNotIn('"gitea"', source)

    def test_forgejo_dry_run_does_not_create_certificate_directories(self):
        result = self.renewal("/docker/forgejo/ts/state|/var/lib/tailscale", "forgejo")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Would renew service cert for forgejo.example-tailnet.ts.net", result.stdout)

    def test_unexpected_forgejo_mount_stops_renewal(self):
        result = self.renewal("/wrong/state|/var/lib/tailscale", "forgejo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Forgejo: unexpected Tailscale state mount", result.stdout)


if __name__ == "__main__":
    unittest.main()
