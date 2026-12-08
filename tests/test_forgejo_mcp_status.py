"""Read-only MCP maintenance regression checks with a synthetic Docker engine."""
import importlib.util
import json
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "mcp_status", Path(__file__).resolve().parents[1] / "docker/forgejo/mcp_status.py")
mcp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mcp)


class FakeDocker:
    def __init__(self, services):
        self.services = services
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[:3] == ("ps", "-aq", "--no-trunc"):
            key = tuple(arg.split("=", 2)[2] for arg in args if arg.startswith("label="))
            return "\n".join(row[0] for row in self.services.get(key, []))
        if args[:4] == ("inspect", "--type", "container", "--format"):
            self.assert_format(args[4])
            for rows in self.services.values():
                for row in rows:
                    if row[0] == args[-1]:
                        return "\n".join(json.dumps(value) for value in row)
        raise AssertionError("Unexpected Docker operation")

    @staticmethod
    def assert_format(value):
        assert value == mcp.FORMAT
        assert ".Config.Env" not in value


def row(ident, project, service, running=True, health="healthy", ports=None, network="bridge"):
    return [ident * 64, project, service, running, health, ports, network]


class MCPStatusTests(unittest.TestCase):
    names = ("forgejo", "forgejo", "forgejo-mcp", "forgejo-mcp")

    def check(self, app=None, tunnel=None, names=None):
        names = names or self.names
        services = {}
        if app is not None:
            services[names[:2]] = app
        if tunnel is not None:
            services[names[2:]] = tunnel
        fake = FakeDocker(services)
        result = mcp.status(*names, run=fake)
        self.assertTrue(all(call[0] in ("ps", "inspect") for call in fake.calls))
        return result, fake.calls

    def test_forgejo_absent_and_stopped(self):
        for app in (None, [row("a", *self.names[:2], running=False)]):
            result, calls = self.check(app)
            self.assertIn("SKIP: Forgejo", result[0])
            self.assertFalse(any("label=com.docker.compose.project=forgejo-mcp" in c for c in calls))

    def test_optional_absent_stopped_and_healthy(self):
        app = [row("a", *self.names[:2])]
        for tunnel, expected in ((None, "absent"),
                                 ([row("b", *self.names[2:], running=False)], "stopped"),
                                 ([row("b", *self.names[2:])], "healthy")):
            result, _ = self.check(app, tunnel)
            self.assertIn(expected, result[0])
            self.assertEqual(result[1], 0)

    def test_custom_identity(self):
        names = ("custom", "git", "private-tunnel", "connector")
        result, _ = self.check([row("a", *names[:2])], [row("b", *names[2:])], names)
        self.assertIn("healthy", result[0])

    def test_unhealthy_and_exposed_tunnel(self):
        app = [row("a", *self.names[:2])]
        for options in ({"health": "unhealthy"}, {"network": "host"},
                        {"ports": {"80/tcp": [{"HostPort": "80"}]}}):
            result, _ = self.check(app, [row("b", *self.names[2:], **options)])
            self.assertEqual(result[1], 1)

    def test_ambiguous_or_mismatched_identity(self):
        app = [row("a", *self.names[:2])]
        for tunnel in ([row("b", *self.names[2:]), row("c", *self.names[2:])],
                       [row("b", "wrong", self.names[3])]):
            with self.assertRaises(mcp.InspectionError):
                self.check(app, tunnel)

    def test_docker_failure_is_not_absence(self):
        def fail(*args):
            raise mcp.InspectionError("Docker inspection failed")
        with self.assertRaises(mcp.InspectionError):
            mcp.status(*self.names, run=fail)
