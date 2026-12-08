"""Command-only installer, updater and uninstaller safety tests."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_installer as installer


class InstallerTests(unittest.TestCase):
    def test_full_source_files_present(self):
        installer.check_source()
        paths = [str(x) for x in installer.file_list()]
        self.assertIn("awtserver_installer.py", paths)
        self.assertIn("docs/quick/android-auto.md", paths)
        self.assertEqual(len(paths), len(set(paths)))

    def test_nested_archive_installs_flat_files_with_existing_manifest(self):
        # GitHub source paths changed, but /opt/awtserver layout and format 2 did not.
        with tempfile.TemporaryDirectory() as td:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as archive:
                for relative in installer.file_list():
                    archive.add(
                        installer.source_file(installer.ROOT, relative),
                        arcname=str(Path("awtserver-archive") / installer.repository_file(relative)),
                    )
            with patch.object(installer, "_download", side_effect=[
                json.dumps({"tag_name": "v0.1.0", "draft": False, "prerelease": False}).encode(),
                json.dumps({"ref": "refs/tags/v0.1.0",
                            "object": {"type": "commit", "sha": "a" * 40}}).encode(),
                buf.getvalue()
            ]):
                source, revision = installer.fetch_release(Path(td))
            self.assertEqual(revision, "a" * 40)
            self.assertTrue((source / "awtserver").is_file())
            self.assertFalse((source / "awtserver").is_dir())
            self.assertEqual(
                installer.manifest_for(installer.ROOT)["files"],
                installer.manifest_for(source)["files"],
            )

    def test_release_resolution_annotated_and_exact_endpoints(self):
        release = {"tag_name": "v0.1.0", "draft": False, "prerelease": False}
        tag_ref = {"ref": "refs/tags/v0.1.0",
                   "object": {"type": "tag", "sha": "a" * 40}}
        tag_object = {"object": {"type": "commit", "sha": "b" * 40}}
        with patch.object(installer, "_download", side_effect=[
            json.dumps(row).encode() for row in (release, tag_ref, tag_object)
        ]) as download:
            self.assertEqual(installer.resolve_release(), ("v0.1.0", "b" * 40))
        self.assertEqual([call.args[0] for call in download.call_args_list], [
            installer.API + "/releases/latest",
            installer.API + "/git/ref/tags/v0.1.0",
            installer.API + "/git/tags/" + "a" * 40,
        ])

    def test_release_rejects_prerelease_draft_and_invalid_tag(self):
        for change in ({"prerelease": True}, {"draft": True},
                       {"tag_name": "main"}, {"tag_name": "v0.1.0-rc.1"},
                       {"tag_name": "../main"}, {"tag_name": "v01.1.0"}):
            row = {"tag_name": "v0.1.0", "draft": False, "prerelease": False, **change}
            with self.subTest(change=change), patch.object(
                installer, "_download", return_value=json.dumps(row).encode()
            ) as download:
                with self.assertRaises(ValueError):
                    installer.resolve_release()
                download.assert_called_once()

    def test_bootstrap_release_resolver_matches_installed_resolver(self):
        import inspect
        script = (installer.ROOT / "install.sh").read_text()
        self.assertIn(inspect.getsource(installer.resolve_release), script)
        self.assertIn("fetch_release(Path(temp), revision=sys.argv[2])", script)

    def test_private_settings_permissions_and_origin(self):
        settings = {"origin": "https://forgejo.example.invalid", "username": "test-user",
                    "token": "synthetic-test-token"}
        for origin in ("http://forgejo.example.invalid", "https://github.com",
                       "https://api.github.com", "https://raw.githubusercontent.com",
                       "https://forgejo.example.invalid/path", "https://user@forgejo.example.invalid",
                       "https://forgejo.example.invalid:65536"):
            with self.subTest(origin=origin), self.assertRaises(installer.PrivateSourceError):
                installer.ForgejoSource({**settings, "origin": origin})
        with tempfile.TemporaryDirectory() as td, patch.object(installer, "checked_parent"):
            path = Path(td) / "source.json"
            installer.save_private_source(path, settings)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(installer.read_private_source(path).origin, settings["origin"])
            path.chmod(0o644)
            with self.assertRaises(installer.PrivateSourceError):
                installer.read_private_source(path)
            path.chmod(0o600)
            alias = path.with_name("alias")
            os.link(path, alias)
            with self.assertRaises(installer.PrivateSourceError):
                installer.read_private_source(path)
            alias.unlink()
            alias.symlink_to(path)
            with self.assertRaises(OSError):
                installer.read_private_source(alias)

    def test_private_stable_release_identity_and_refusal(self):
        private = installer.ForgejoSource({"origin": "https://forgejo.example.invalid",
                                        "username": "test-user", "token": "synthetic-test-token"})
        identity = {"full_name": installer.REPOSITORY, "private": True}
        release = {"tag_name": "v0.1.1", "draft": False, "prerelease": False,
                   "published_at": "2026-01-01T00:00:00Z"}
        with patch.object(private, "api", side_effect=[identity, release]) as api:
            self.assertEqual(private.latest(), "v0.1.1")
        self.assertEqual([c.args[0] for c in api.call_args_list], ["", "/releases/latest"])
        for change in ({"draft": True}, {"prerelease": True}, {"tag_name": "main"},
                       {"tag_name": "v01.1.0"}, {"tag_name": "v0.1.1-rc"},
                       {"published_at": "0001-01-01T00:00:00Z"}):
            with patch.object(private, "api", side_effect=[identity, {**release, **change}]), \
                    self.assertRaises(installer.PrivateSourceError):
                private.latest()
        with patch.object(private, "api", return_value={**identity, "private": False}), \
                self.assertRaises(installer.PrivateSourceError):
            private.latest()

    def test_private_archive_pins_and_peels_exact_tag(self):
        private = installer.ForgejoSource({"origin": "https://forgejo.example.invalid",
                                        "username": "test-user", "token": "synthetic-test-token"})
        for annotated in (False, True):
            tag, commit = "v0.1.1", "b" * 40
            obj = "a" * 40 if annotated else commit
            ref = "refs/tags/" + tag
            for changed in (False, True):
                calls = []
                def git(cwd, *args, authenticated=False, output=None):
                    calls.append((args, authenticated))
                    if args[0] == "ls-remote":
                        return obj + "\t" + ref + "\n" + (
                            commit + "\t" + ref + "^{}\n" if annotated else "")
                    if args[0] == "rev-parse":
                        if args[1] == "FETCH_HEAD":
                            return ("c" * 40 if changed else obj) + "\n"
                        return commit + "\n"
                    if args[0] == "archive":
                        output.write(b"archive")
                    return None
                with tempfile.TemporaryDirectory() as td, \
                        patch.object(private, "latest", return_value=tag), \
                        patch.object(private, "git", side_effect=git):
                    if changed:
                        with self.assertRaises(installer.PrivateSourceError):
                            private.archive_latest(Path(td))
                    else:
                        self.assertEqual(private.archive_latest(Path(td)), (tag, commit, b"archive"))
                        self.assertIn((("archive", "--format=tar.gz",
                                        "--prefix=awtserver-" + commit + "/", commit), False), calls)
                self.assertTrue(all(args[0] in ("ls-remote", "fetch") for args, auth in calls if auth))

    def test_private_git_auth_is_not_in_argv_or_persistent_config(self):
        private = installer.ForgejoSource({"origin": "https://forgejo.example.invalid",
                                        "username": "test-user", "token": "synthetic-test-token"})
        with tempfile.TemporaryDirectory() as td, \
                patch.object(installer.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b""
            private.git(td, "ls-remote", private.remote, authenticated=True)
            args, kwargs = run.call_args
            self.assertNotIn(private.token, str(args))
            self.assertEqual(kwargs["env"]["GIT_CONFIG_GLOBAL"], "/dev/null")
            self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https")
            options = {kwargs["env"][f"GIT_CONFIG_KEY_{i}"]: kwargs["env"][f"GIT_CONFIG_VALUE_{i}"]
                       for i in range(int(kwargs["env"]["GIT_CONFIG_COUNT"]))}
            self.assertEqual(options["http.followRedirects"], "false")
            self.assertEqual(options["http.sslVerify"], "true")
            self.assertEqual(options["credential.helper"], "")
        with self.assertRaises(installer.PrivateSourceError):
            installer.NoPrivateRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid")

    def test_private_fetch_never_falls_back_and_requires_capability(self):
        for capable in (True, False):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as archive:
                for relative in installer.file_list():
                    raw = installer.source_file(installer.ROOT, relative).read_bytes()
                    if not capable and str(relative) == "awtserver":
                        raw = raw.replace(b"# AWTSERVER_EXPLICIT_FORGEJO_V1", b"# old launcher")
                    info = tarfile.TarInfo(str(Path("awtserver-archive") / installer.repository_file(relative)))
                    info.size = len(raw)
                    archive.addfile(info, io.BytesIO(raw))
            with tempfile.TemporaryDirectory() as td, \
                    patch.object(installer, "command_install_guard"), \
                    patch.object(installer, "read_private_source") as read, \
                    patch.object(installer, "_download", side_effect=AssertionError("GitHub fallback")):
                read.return_value.archive_latest.return_value = ("v0.1.1", "b" * 40, buf.getvalue())
                if capable:
                    source, revision = installer.fetch_release(Path(td), forgejo=True)
                    self.assertEqual(revision, "b" * 40)
                    installer.check_source(source)
                else:
                    with self.assertRaisesRegex(installer.PrivateSourceError, "predates"):
                        installer.fetch_release(Path(td), forgejo=True)
        with tempfile.TemporaryDirectory() as td, patch.object(installer, "command_install_guard"), \
                patch.object(installer, "read_private_source", side_effect=FileNotFoundError), \
                patch.object(installer, "_download", side_effect=AssertionError("GitHub fallback")):
            with self.assertRaises(installer.PrivateSourceError):
                installer.fetch_release(Path(td), forgejo=True)

    def test_public_default_ignores_private_settings(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(installer, "read_private_source", side_effect=AssertionError("Private access")), \
                patch.object(installer, "resolve_release", side_effect=ValueError("public selected")) as resolve:
            with self.assertRaisesRegex(ValueError, "public selected"):
                installer.fetch_release(Path(td))
            resolve.assert_called_once_with()

    def test_preview_writes_nothing(self):
        with patch.object(installer, "install", side_effect=AssertionError("apply called")):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(installer.main([]), 0)
        self.assertIn("Preview only", output.getvalue())

    def test_apply_is_explicit_and_service_apply_guard_is_not_relaxed(self):
        with patch.object(installer, "install") as apply:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(installer.main(["install", "--apply"]), 0)
            apply.assert_called_once_with()
        with patch.object(installer, "command_install_guard",
                          side_effect=ValueError("root only")):
            with self.assertRaisesRegex(ValueError, "root only"):
                installer.install()

    def test_debian12_omv_command_only_guard(self):
        with patch.object(installer.os, "geteuid", return_value=0), \
             patch.object(installer.awtserver, "parse_os_release",
                          return_value={"ID": "debian", "VERSION_ID": "12"}), \
             patch.object(installer.awtserver, "apply_guard",
                          side_effect=AssertionError("VM write guard invoked")):
            installer.command_install_guard()
        with patch.object(installer.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(ValueError, "root"):
                installer.command_install_guard()
        with patch.object(installer.os, "geteuid", return_value=0), \
             patch.object(installer.awtserver, "parse_os_release",
                          return_value={"ID": "ubuntu", "VERSION_ID": "24"}):
            with self.assertRaisesRegex(ValueError, "Debian"):
                installer.command_install_guard()

    def test_rejects_existing_command_or_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "install"
            cmd = root / "command"
            cmd.symlink_to(root / "missing")
            with self.assertRaisesRegex(ValueError, "Existing"):
                installer.target_is_clear(dest, cmd)
            cmd.unlink()
            dest.mkdir()
            with self.assertRaisesRegex(ValueError, "Existing"):
                installer.target_is_clear(dest, cmd)

    def test_exact_format2_to_format5_agent_payload_migration(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dest, command = base / "program", base / "command"
            with patch.object(installer, "command_install_guard"), \
                 patch.object(installer, "checked_parent"), \
                 patch.object(installer, "require_root_owned"):
                with patch.object(installer, "FORMAT", 2):
                    installer.install(dest=dest, command=command, revision="legacy")
                self.assertEqual(installer.checked_install(dest, command)["format"], 2)
                missing = subprocess.run([sys.executable, str(command), "agent", "status"],
                                         capture_output=True, text=True)
                self.assertEqual(missing.returncode, 1)
                self.assertIn("payload absent", missing.stderr)
                self.assertTrue(installer.update(installer.ROOT, dest=dest, command=command, revision="new"))
                self.assertEqual(installer.checked_install(dest, command)["format"], 5)
                check = subprocess.run([sys.executable, str(command), "agent", "status", "--json"],
                                       capture_output=True, text=True)
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn("components", json.loads(check.stdout))
                self.assertFalse(any(p.name == "__pycache__" for p in dest.rglob("*")))
                installer.uninstall(dest, command)
                self.assertFalse(dest.exists())

    def test_format3_to_format5_with_real_packaged_omv_import(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dest, command = base / "program", base / "command"
            with patch.object(installer, "command_install_guard"), \
                 patch.object(installer, "checked_parent"), \
                 patch.object(installer, "require_root_owned"):
                with patch.object(installer, "FORMAT", 3):
                    installer.install(dest=dest, command=command, revision="format3")
                self.assertEqual(installer.checked_install(dest, command)["format"], 3)
                self.assertFalse((dest / "awtserver_agent_omv_manage.py").exists())
                self.assertTrue(installer.update(installer.ROOT, dest=dest, command=command))
                self.assertEqual(installer.checked_install(dest, command)["format"], 5)
                probe = subprocess.run([sys.executable, "-I", "-B", "-c",
                    "import sys; sys.path.insert(0,sys.argv[1]); "
                    "import awtserver_agent_omv_manage as m; "
                    "assert str(m.r.ROOT)==sys.argv[1]; "
                    "assert m.preview('enable')['fresh_enrollment_supported'] is True",
                    str(dest)], capture_output=True, text=True)
                self.assertEqual(probe.returncode, 0, probe.stderr)
                installer.uninstall(dest, command)

    def test_format4_migration_omits_experiments(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dest, command = base / "program", base / "command"
            with patch.object(installer, "command_install_guard"), \
                 patch.object(installer, "checked_parent"), \
                 patch.object(installer, "require_root_owned"):
                with patch.object(installer, "FORMAT", 4):
                    installer.install(dest=dest, command=command, revision="format4")
                self.assertEqual(installer.checked_install(dest, command)["format"], 4)
                self.assertTrue((dest / "awtserver_agent_service_broker.py").exists())
                self.assertTrue(installer.update(installer.ROOT, dest=dest, command=command))
                self.assertEqual(installer.checked_install(dest, command)["format"], 5)
                for name in installer.EXPERIMENTAL_FILES:
                    self.assertFalse((dest / name).exists(), name)
                probe = subprocess.run([sys.executable, "-I", "-B", "-c",
                    "import sys; sys.path.insert(0,sys.argv[1]); "
                    "import awtserver_agent_omv_manage as m; "
                    "assert m.r.identities.dedicated_identity",
                    str(dest)], capture_output=True, text=True)
                self.assertEqual(probe.returncode, 0, probe.stderr)
                installer.uninstall(dest, command)

    def test_real_install_update_uninstall_code_only(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dest, command = base / "program", base / "command"
            unrelated = base / "my-data"
            unrelated.write_text("preserve this")
            with patch.object(installer, "command_install_guard"), \
                 patch.object(installer, "checked_parent"), \
                 patch.object(installer, "require_root_owned"):
                installer.install(dest=dest, command=command, revision="old")
                self.assertEqual(command.resolve(), dest / "awtserver")
                self.assertTrue((dest / installer.MARKER).exists())
                self.assertEqual((dest / "awtserver").stat().st_mode & 0o777, 0o755)
                self.assertEqual((dest / "awtserver.py").stat().st_mode & 0o777, 0o644)
                self.assertEqual(installer.checked_install(dest, command)["revision"], "old")
                check = subprocess.run([sys.executable, str(command), "docs", "android-auto"],
                                       capture_output=True, text=True, check=False)
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn("Tailscale Auto Rules", check.stdout)
                # Command execution must not add __pycache__ to managed files.
                self.assertFalse(any(p.name == "__pycache__" for p in dest.rglob("*")))

                with self.assertRaisesRegex(ValueError, "Existing"):
                    installer.install(dest=dest, command=command)

                source = base / "new-source"
                for rel in installer.file_list():
                    output = source / rel
                    output.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(installer.source_file(installer.ROOT, rel), output)
                guide = source / "docs/quick/android-auto.md"
                guide.write_text(guide.read_text() + "\nNew test revision.\n")
                self.assertTrue(installer.update(source, dest=dest, command=command,
                                                 revision="new"))
                self.assertEqual(installer.checked_install(dest, command)["revision"], "new")
                self.assertFalse(installer.update(source, dest=dest, command=command,
                                                  revision="new"))
                self.assertIn("New test revision.", guide.read_text())
                self.assertEqual(unrelated.read_text(), "preserve this")

                extra = dest / "user-file.txt"
                extra.write_text("preserve")
                with self.assertRaisesRegex(ValueError, "foreign"):
                    installer.uninstall(dest, command)
                self.assertEqual(extra.read_text(), "preserve")
                extra.unlink()

                code = dest / "awtserver_docs.py"
                code.write_text(code.read_text() + "\n# change\n")
                with self.assertRaisesRegex(ValueError, "changed"):
                    installer.uninstall(dest, command)
                self.assertTrue(command.is_symlink())
                code.write_bytes(source.joinpath("awtserver_docs.py").read_bytes())

                installer.uninstall(dest, command)
                self.assertFalse(os.path.lexists(dest))
                self.assertFalse(os.path.lexists(command))
                self.assertEqual(unrelated.read_text(), "preserve this")


if __name__ == "__main__":
    unittest.main()
