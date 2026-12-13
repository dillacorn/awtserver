"""Render the affected Compose templates without starting containers."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = shutil.which("docker-compose")


@unittest.skipUnless(COMPOSE, "Docker Compose executable unavailable")
class ApplicationLogRotationTests(unittest.TestCase):
    def test_application_log_limits(self):
        for name, filename in (
            ("calibre", "compose_example.yml"),
            ("watchparty", "compose.yml"),
        ):
            with self.subTest(service=name), tempfile.TemporaryDirectory() as tmp:
                # Do not load service .env files or contact a Docker daemon.
                folder = Path(tmp)
                template = folder / "compose.yml"
                shutil.copyfile(ROOT / "docker" / name / filename, template)
                (folder / "empty.env").touch()
                result = subprocess.run(
                    [COMPOSE, "--env-file", str(folder / "empty.env"),
                     "-p", name, "-f", str(template), "config", "--format", "json"],
                    cwd=folder, capture_output=True, text=True, check=True, timeout=30,
                )
                services = json.loads(result.stdout)["services"]
                self.assertEqual(services[name]["logging"], {
                    "driver": "json-file",
                    "options": {"max-size": "50m", "max-file": "3"},
                })
                self.assertFalse(services["nginx"].get("logging"))
