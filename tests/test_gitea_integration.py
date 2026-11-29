"""Offline checks for Gitea's optional Tailscale/LAN integration."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "docker/gitea"
RENEW = ROOT / "docker/tailscale-certs/renew.sh"


class GiteaIntegrationTests(unittest.TestCase):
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
        for key in ("GITEA_DB_PASSWORD", "GITEA_SECRET_KEY", "GITEA_INTERNAL_TOKEN"):
            self.assertEqual(env[key], "")
        self.assertEqual(env["GITEA_ACTIONS_ENABLED"], "false")
        self.assertIn("/.env", (SERVICE / ".gitignore").read_text().splitlines())

    def renewal(self, mount):
        # Exercise the real renewal functions with fake Docker/Tailscale calls.
        source = RENEW.read_text().rsplit('main "$@"', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            host_dir = Path(tmp) / "host"
            service_dir = Path(tmp) / "gitea"
            code = source + r'''
HOST_CERT_DIR="$1"
SERVICE_CERT_DIR[gitea]="$2"
DRY_RUN=1
# No real command may write to disk or contact a daemon.
tailscale() {
    [[ "$1" == status ]] || return 97
    printf '%s\n' '{"Self":{"DNSName":"host.example-tailnet.ts.net."}}'
}
docker() {
    if [[ "$1" == inspect && "$2" == tailscale-gitea ]]; then
        if [[ "${3:-}" == --format ]]; then
            printf '%s\n' "$MOUNT"
        fi
    elif [[ "$1" == inspect && "$2" == -f ]]; then
        printf 'true\n'
    elif [[ "$1 $2 $3 $4" == 'exec tailscale-gitea tailscale status' ]]; then
        printf '%s\n' '{"Self":{"DNSName":"gitea.example-tailnet.ts.net."}}'
    else
        return 97
    fi
}
renew_host_cert
renew_service_cert gitea
'''
            result = subprocess.run(["bash", "-c", code, "test-renew", str(host_dir),
                                     str(service_dir)], text=True, capture_output=True,
                                    env=dict(os.environ, MOUNT=mount), check=False)
            self.assertFalse(host_dir.exists())
            self.assertFalse(service_dir.exists())
            return result

    def test_dry_run_does_not_create_certificate_directories(self):
        result = self.renewal("/docker/gitea/ts/state|/var/lib/tailscale")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Would renew service cert for gitea.example-tailnet.ts.net", result.stdout)

    def test_unexpected_gitea_mount_stops_renewal(self):
        result = self.renewal("/wrong/state|/var/lib/tailscale")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Gitea: unexpected Tailscale state mount", result.stdout)


if __name__ == "__main__":
    unittest.main()
