#!/usr/bin/env python3
"""Lifecycle for awtserver *program files only* on Debian 12/13.

Installing the CLI does not permit service writes: awtserver.apply_guard is a
separate VM-only gate that is never changed by this installer.
Only /opt/awtserver and /usr/local/bin/awtserver are managed.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from urllib.parse import urlsplit

import awtserver
import awtserver_docs

HERE = Path(__file__).resolve().parent
# Repository source is nested; installed program files remain flat.
ROOT = HERE if (HERE / "docs" / "quick").is_dir() else HERE.parent
TARGET = Path("/opt/awtserver")
LINK = Path("/usr/local/bin/awtserver")
LEGACY_FILES = (
    "awtserver", "awtserver.py", "awtserver_tui.py",
    "awtserver_cron.py", "awtserver_docs.py", "awtserver_installer.py",
    "awtserver_storage.py", "awtserver_snapraid.py", "awtserver_backup.py",
    "awtserver_monitor.py", "awtserver_schedule_review.py",
)
AGENT_FILES = (
    "awtserver_agent_manage.py", "awtserver_agent_pilot.py",
    "awtserver_agent_incidents.py", "awtserver_agent_native_status.py",
    "awtserver_agent_storage_pressure.py", "awtserver_agent_docker_status.py",
    "awtserver_agent_diagnostics.py", "awtserver_agent_services.py",
    "awtserver_agent_systemd_status.py", "awtserver_agent_backup_status.py",
    "awtserver_agent_readonly.py", "awtserver_agent_notifications.py",
    "awtserver_agent_scheduled.py",
    "awtserver_agent_components.py", "awtserver_agent_history_publisher.py",
    "awtserver_agent_service_ledger.py", "awtserver_agent_service_cycle.py",
    "awtserver_agent_service_worker.py", "awtserver_agent_service_broker.py",
    "awtserver_agent_inference_enrollment_vm.py", "awtserver_agent_runtime_vm.py",
    "awtserver_agent_runtime_owner_vm.py", "awtserver_agent_docker_inventory_vm.py",
    "awtserver_agent_docker_maintenance_vm.py", "awtserver_agent_docker_preview.py",
    "docs/agent/systemd/awtserver-investigation.service",
    "docs/agent/systemd/awtserver-investigation.timer",
    "docs/agent/systemd/awtserver-history-publisher.service",
    "docs/agent/systemd/awtserver-history-publisher.timer",
    "docs/agent/systemd/awtserver-agent-monitor.service",
    "docs/agent/systemd/awtserver-agent-monitor.timer",
)
PRODUCTION_FILES = (
    "awtserver_agent_omv_manage.py", "awtserver_agent_notification_rollout.py",
    "awtserver_agent_notification_ntfy.py", "awtserver_agent_notification_ntfy_vm.py",
    "awtserver_agent_notification_mail_vm.py", "awtserver_agent_docker_observer.py",
    "awtserver_agent_docker_status_vm.py",
    "docs/agent/systemd/awtserver-docker-observer.service",
    "docs/agent/systemd/awtserver-docker-observer.timer",
    "docs/agent/systemd/awtserver-notify.service",
    "docs/agent/systemd/awtserver-notify.timer",
)
FORMAT3_FILES = LEGACY_FILES + AGENT_FILES
FORMAT4_FILES = FORMAT3_FILES + PRODUCTION_FILES
# Retain exact old manifests for migration, but don't distribute unfinished
# inference, recovery, history-publication or Docker-maintenance experiments.
EXPERIMENTAL_FILES = {
    "awtserver_agent_components.py", "awtserver_agent_history_publisher.py",
    "awtserver_agent_service_ledger.py", "awtserver_agent_service_cycle.py",
    "awtserver_agent_service_worker.py", "awtserver_agent_service_broker.py",
    "awtserver_agent_inference_enrollment_vm.py", "awtserver_agent_runtime_vm.py",
    "awtserver_agent_runtime_owner_vm.py", "awtserver_agent_docker_maintenance_vm.py",
    "docs/agent/systemd/awtserver-investigation.service",
    "docs/agent/systemd/awtserver-investigation.timer",
    "docs/agent/systemd/awtserver-history-publisher.service",
    "docs/agent/systemd/awtserver-history-publisher.timer",
}
FILES = tuple(name for name in FORMAT4_FILES if name not in EXPERIMENTAL_FILES)
MARKER = ".awtserver-managed.json"
FORMAT = 5
API = "https://api.github.com/repos/dillacorn/awtserver"
ARCHIVE = "https://codeload.github.com/dillacorn/awtserver/tar.gz/"
MAX_DOWNLOAD = 20 * 1024 * 1024
# AWTSERVER_EXPLICIT_GITEA_V1
# AWTSERVER_EXPLICIT_FORGEJO_V1
PRIVATE_SOURCE = Path("/etc/awtserver-update-source.json")
REPOSITORY = "dillacorn/awtserver"
STABLE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
GIT = "/usr/bin/git"


def file_list(format_version=None) -> list[Path]:
    format_version = FORMAT if format_version is None else format_version
    formats = {2: LEGACY_FILES, 3: FORMAT3_FILES, 4: FORMAT4_FILES, 5: FILES}
    if format_version not in formats:
        raise ValueError("Unsupported installer format")
    return [Path(p) for p in formats[format_version]] + [
        Path("docs/quick") / row[3] for row in awtserver_docs.entries()
    ] + [Path("docs/examples/omv-schedules-2026-10-22.json")]


def repository_file(relative: Path) -> Path:
    """Map an installed filename to its location in the source repository."""
    return relative if relative.parts[0] == "docs" else Path("awtserver") / relative


def source_file(source: Path, relative: Path) -> Path:
    """Allow a repository checkout or a flat verified download staging tree."""
    nested = source / "awtserver"
    if nested.is_symlink():
        raise ValueError("Symlinked awtserver source path")
    if relative.parts[0] != "docs" and nested.is_dir():
        return nested / relative
    return source / relative


def check_source(source: Path = ROOT) -> None:
    if source.is_symlink() or not source.is_dir():
        raise ValueError("Missing or unsafe installer source directory")
    for relative in file_list():
        path = source_file(source, relative)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or unsafe installer source: {relative}")
        if not path.resolve().is_relative_to(source.resolve()):
            raise ValueError("Source escaped repository")
    launcher = source_file(source, Path("awtserver")).read_text(encoding="utf-8")
    if not launcher.startswith("#!/usr/bin/env python3"):
        raise ValueError("Unrecognized awtserver launcher")


def command_install_guard() -> None:
    """Permits installing ONLY these program files on Debian Stable / OMV."""
    if os.geteuid() != 0:
        raise ValueError("Command installation requires root")
    info = awtserver.parse_os_release()
    if info.get("ID") != "debian" or info.get("VERSION_ID") not in ("12", "13"):
        raise ValueError("Command installation requires Debian 12 or 13")
    # Crucial: this does not invoke, patch or disable apply_guard().
    # Mutating service commands remain disposable-Debian-13-VM-only.


def checked_parent(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Unsafe installer parent directory")
    st = path.stat()
    if st.st_uid != 0 or st.st_mode & 0o022:
        raise ValueError("Installer parent must be root-owned and not group-writable")


def target_is_clear(dest: Path = TARGET, command: Path = LINK) -> None:
    if os.path.lexists(dest) or os.path.lexists(command):
        raise ValueError("Existing installation or command found; refusing overwrite")
    checked_parent(dest.parent)
    checked_parent(command.parent)


def manifest_for(source: Path, revision: str = "local") -> dict:
    return {
        "format": FORMAT,
        "revision": revision,
        "files": {
            str(p): hashlib.sha256(source_file(source, p).read_bytes()).hexdigest()
            for p in file_list()
        },
    }


def require_root_owned(path: Path) -> None:
    if path.stat().st_uid != 0:
        raise ValueError("Managed program file must be root-owned")


def checked_install(dest: Path = TARGET, command: Path = LINK) -> dict:
    """Reject foreign files, modifications, symlinks and redirected commands."""
    checked_parent(dest.parent)
    checked_parent(command.parent)
    if dest.is_symlink() or not dest.is_dir():
        raise ValueError("No verified awtserver installation")
    require_root_owned(dest)
    if dest.stat().st_mode & 0o022:
        raise ValueError("Managed program directory is writable by others")
    if not command.is_symlink() or os.readlink(command) != str(dest / "awtserver"):
        raise ValueError("Command does not point to the managed installation")
    marker = dest / MARKER
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("Missing or unsafe managed installation marker")
    require_root_owned(marker)
    data = json.loads(marker.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or set(data) != {"format", "revision", "files"}
            or type(data["format"]) is not int or data["format"] not in (2, 3, 4, 5)
            or not isinstance(data["revision"], str) or not isinstance(data["files"], dict)):
        raise ValueError("Unsupported or modified installation manifest")
    expected = {str(p) for p in file_list(data["format"])}
    if set(data["files"]) != expected:
        raise ValueError("Unsupported or modified installation manifest")
    # Do not delete or replace directories containing user-added files.
    actual_files = set()
    for path in dest.rglob("*"):
        if path.is_symlink():
            raise ValueError("Symlink in managed installation; refusing changes")
        rel = str(path.relative_to(dest))
        if path.is_file():
            actual_files.add(rel)
            require_root_owned(path)
            if path.stat().st_mode & 0o022:
                raise ValueError("Managed file is writable by others")
        elif path.is_dir():
            require_root_owned(path)
            if path.stat().st_mode & 0o022:
                raise ValueError("Unsafe managed subdirectory permissions")
        else:
            raise ValueError("Unexpected installation entry")
    if actual_files != expected | {MARKER}:
        raise ValueError("Modified or foreign installation files; refusing changes")
    for rel, digest in data["files"].items():
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid managed file hash")
        if hashlib.sha256((dest / rel).read_bytes()).hexdigest() != digest:
            raise ValueError("Installed program file changed; refusing overwrite")
    return data


def write_stage(source: Path, parent: Path, revision: str = "local") -> Path:
    check_source(source)
    stage = Path(tempfile.mkdtemp(prefix=".awtserver-stage-", dir=parent))
    try:
        for rel in file_list():
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            ancestor = path.parent
            while ancestor != stage:
                ancestor.chmod(0o755)
                ancestor = ancestor.parent
            shutil.copyfile(source_file(source, rel), path, follow_symlinks=False)
            path.chmod(0o755 if str(rel) == "awtserver" else 0o644)
        marker = stage / MARKER
        marker.write_text(json.dumps(manifest_for(stage, revision), sort_keys=True) + "\n",
                          encoding="utf-8")
        marker.chmod(0o644)
        stage.chmod(0o755)
        return stage
    except Exception:
        shutil.rmtree(stage)
        raise


def remove_verified_tree(dest: Path, data: dict) -> None:
    """Unlink only files explicitly recorded in a validated manifest."""
    for rel in data["files"]:
        (dest / rel).unlink()
    (dest / MARKER).unlink()
    directories = sorted((p for p in dest.rglob("*") if p.is_dir()),
                         key=lambda p: len(p.parts), reverse=True)
    for path in directories:
        path.rmdir()  # fail rather than remove any unexpected content
    dest.rmdir()


def install(source: Path = ROOT, dest: Path = TARGET,
            command: Path = LINK, revision: str = "local") -> None:
    command_install_guard()
    check_source(source)
    target_is_clear(dest, command)
    stage = write_stage(source, dest.parent, revision)
    placed = False
    try:
        target_is_clear(dest, command)
        stage.rename(dest)
        placed = True
        try:
            command.symlink_to(dest / "awtserver")
        except Exception:
            # No pre-existing installation: safe to roll back only known files.
            # Do not delete an unexpected foreign entry if one raced in.
            if not os.path.lexists(command):
                data = json.loads((dest / MARKER).read_text())
                remove_verified_tree(dest, data)
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def update(source: Path, dest: Path = TARGET, command: Path = LINK,
           revision: str = "local") -> bool:
    command_install_guard()
    old = checked_install(dest, command)
    check_source(source)
    new = manifest_for(source, revision)
    if old["files"] == new["files"]:
        return False
    stage = write_stage(source, dest.parent, revision)
    rollback = Path(tempfile.mkdtemp(prefix=".awtserver-previous-", dir=dest.parent))
    rollback.rmdir()  # reserve unique name without overwriting any other path
    moved = False
    try:
        # Only a verified owned tree may be renamed.
        checked_install(dest, command)
        dest.rename(rollback)
        moved = True
        try:
            stage.rename(dest)
        except Exception:
            rollback.rename(dest)
            moved = False
            raise
        if checked_install(dest, command) != new:
            raise ValueError("Updated program verification failed; preserve previous code")
        # New version is live; previous files are strictly verified managed
        # files. Preserve them if deletion fails rather than deleting foreign data.
        remove_verified_tree(rollback, old)
        moved = False
        return True
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        if moved and rollback.exists():
            # Preserve rollback for manual recovery rather than deleting data.
            print(f"Previous verified program files retained: {rollback}", file=sys.stderr)


def uninstall(dest: Path = TARGET, command: Path = LINK) -> None:
    command_install_guard()
    data = checked_install(dest, command)
    # Only code recorded in the exact manifest, never /etc, /var/lib or
    # app data. Delete command last.
    remove_verified_tree(dest, data)
    if command.is_symlink() and os.readlink(command) == str(dest / "awtserver"):
        command.unlink()


def _download(url: str, max_bytes: int = MAX_DOWNLOAD) -> bytes:
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "awtserver-cli"}),
        timeout=25,
    ) as response:
        length = response.read(max_bytes + 1)
    if len(length) > max_bytes:
        raise ValueError("Remote source exceeds download limit")
    return length


def resolve_release():
    """Return the stable release tag and exact commit, never fall back to main."""
    def api(path):
        return json.loads(_download(API + path, max_bytes=500_000).decode("utf-8"))

    release = api("/releases/latest")
    tag = release.get("tag_name")
    if (release.get("draft") is not False or release.get("prerelease") is not False
            or not isinstance(tag, str)
            or not re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", tag)):
        raise ValueError("No supported stable awtserver release")
    ref = api("/git/ref/tags/" + tag)
    if ref.get("ref") != "refs/tags/" + tag:
        raise ValueError("Unexpected release tag reference")
    obj = ref["object"]
    for _ in range(5):
        sha = obj.get("sha")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Invalid release object")
        if obj.get("type") == "commit":
            return tag, sha
        if obj.get("type") != "tag":
            break
        obj = api("/git/tags/" + sha)["object"]
    raise ValueError("Release tag does not resolve to a commit")

class PrivateSourceError(ValueError):
    """Only fixed, credential-free error messages."""


class NoPrivateRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PrivateSourceError("Unexpected redirect from configured Forgejo origin")


def validate_private_origin(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"https://[a-zA-Z0-9][a-zA-Z0-9.-]*(?::[0-9]{1,5})?", value):
        raise PrivateSourceError("Expected an HTTPS origin without path or credentials")
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        if (not host or any(host == domain or host.endswith("." + domain)
                            for domain in ("github.com", "githubusercontent.com"))
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
            raise ValueError()
    except ValueError:
        raise PrivateSourceError("Invalid private Forgejo origin") from None
    return value


def read_private_source(path):
    checked_parent(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > 8192):
            raise PrivateSourceError("Unsafe private source settings; expected owned 0600 file")
        raw = stream.read(8193)
        if len(raw) > 8192:
            raise PrivateSourceError("Oversized private source settings")
        try:
            return ForgejoSource(json.loads(raw))
        except (UnicodeError, json.JSONDecodeError):
            raise PrivateSourceError("Invalid private source settings") from None


def save_private_source(path, settings):
    checked_parent(path.parent)
    ForgejoSource(settings)
    if os.path.lexists(path):
        read_private_source(path)
    fd, name = tempfile.mkstemp(prefix=".awtserver-source-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(settings, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class ForgejoSource:
    def __init__(self, settings):
        if not isinstance(settings, dict) or set(settings) != {"origin", "username", "token"}:
            raise PrivateSourceError("Invalid private source settings")
        self.origin = validate_private_origin(settings["origin"])
        self.username = settings["username"]
        self.token = settings["token"]
        if not isinstance(self.username, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", self.username):
            raise PrivateSourceError("Invalid Forgejo username")
        if not isinstance(self.token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,512}", self.token):
            raise PrivateSourceError("Invalid Forgejo read-only access token")
        self.remote = self.origin + "/" + REPOSITORY + ".git"
        self.api_root = self.origin + "/api/v1/repos/" + REPOSITORY

    def api(self, path):
        if path not in ("", "/releases/latest"):
            raise PrivateSourceError("Unsupported private metadata endpoint")
        request = urllib.request.Request(self.api_root + path, headers={
            "Authorization": "token " + self.token, "Accept": "application/json",
            "User-Agent": "awtserver-cli",
        })
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoPrivateRedirect())
        try:
            with opener.open(request, timeout=25) as response:
                raw = response.read(500001)
            if len(raw) > 500000:
                raise PrivateSourceError("Private metadata exceeds download limit")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            if isinstance(exc, PrivateSourceError):
                raise
            raise PrivateSourceError("Forgejo metadata request failed") from None
        if not isinstance(data, dict):
            raise PrivateSourceError("Malformed Forgejo metadata")
        return data

    def verify_repository(self):
        info = self.api("")
        if info.get("full_name") != REPOSITORY or info.get("private") is not True:
            raise PrivateSourceError("Unexpected private repository identity")

    def latest(self):
        self.verify_repository()
        release = self.api("/releases/latest")
        tag = release.get("tag_name")
        published = release.get("published_at")
        if (not isinstance(tag, str) or not STABLE_TAG.fullmatch(tag)
                or release.get("draft") is not False or release.get("prerelease") is not False
                or not isinstance(published, str) or not published or published.startswith("0001-")):
            raise PrivateSourceError("No supported published stable Forgejo release")
        return tag

    def git(self, cwd, *args, authenticated=False, output=None):
        # Never store credentials in remotes, argv, Git config files or logs.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "LC_ALL": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
               "GIT_ALLOW_PROTOCOL": "https"}
        if authenticated:
            auth = base64.b64encode((self.username + ":" + self.token).encode()).decode("ascii")
            options = {"http.extraHeader": "Authorization: Basic " + auth,
                       "http.followRedirects": "false", "http.sslVerify": "true",
                       "credential.helper": "", "http.lowSpeedLimit": "1024",
                       "http.lowSpeedTime": "30"}
            env["GIT_CONFIG_COUNT"] = str(len(options))
            for i, (key, value) in enumerate(options.items()):
                env[f"GIT_CONFIG_KEY_{i}"] = key
                env[f"GIT_CONFIG_VALUE_{i}"] = value
        try:
            result = subprocess.run([GIT, "-C", str(cwd), *args], env=env,
                                    stdin=subprocess.DEVNULL,
                                    stdout=output if output is not None else subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=180, check=False)
        except (OSError, subprocess.SubprocessError):
            raise PrivateSourceError("Forgejo Git operation failed") from None
        if result.returncode:
            raise PrivateSourceError("Forgejo Git operation failed")
        return result.stdout.decode("ascii") if output is None else None

    def archive_latest(self, directory):
        tag = self.latest()
        ref = "refs/tags/" + tag
        with tempfile.TemporaryDirectory(prefix="awtserver-forgejo-", dir=directory) as temp:
            self.git(temp, "init", "--bare", "--template=", "-q")
            refs = {}
            for line in self.git(temp, "ls-remote", "--exit-code", self.remote,
                                 ref, ref + "^{}", authenticated=True).splitlines():
                fields = line.split("\t")
                if (len(fields) != 2 or not COMMIT_SHA.fullmatch(fields[0])
                        or fields[1] not in (ref, ref + "^{}") or fields[1] in refs):
                    raise PrivateSourceError("Unexpected Forgejo tag reference")
                refs[fields[1]] = fields[0]
            if ref not in refs:
                raise PrivateSourceError("Published release has no matching Git tag")
            self.git(temp, "fetch", "--no-tags", "--depth=1", self.remote, ref, authenticated=True)
            fetched = self.git(temp, "rev-parse", "FETCH_HEAD").strip()
            commit = self.git(temp, "rev-parse", "FETCH_HEAD^{commit}").strip()
            if (fetched != refs[ref] or not COMMIT_SHA.fullmatch(commit)
                    or commit != refs.get(ref + "^{}", refs[ref])):
                raise PrivateSourceError("Forgejo release tag changed or does not resolve to a commit")
            with tempfile.TemporaryFile(dir=directory) as archive:
                self.git(temp, "archive", "--format=tar.gz", "--prefix=awtserver-" + commit + "/",
                         commit, output=archive)
                archive.seek(0)
                payload = archive.read(MAX_DOWNLOAD + 1)
        if len(payload) > MAX_DOWNLOAD:
            raise PrivateSourceError("Private source exceeds download limit")
        return tag, commit, payload


def source_main(argv=None):
    parser = argparse.ArgumentParser(prog="awtserver source")
    commands = parser.add_subparsers(dest="action")
    commands.add_parser("status")
    commands.add_parser("github")
    configure = commands.add_parser("forgejo")
    configure.add_argument("origin")
    configure.add_argument("username")
    args = parser.parse_args(argv)
    try:
        command_install_guard()
        path = PRIVATE_SOURCE
        if args.action in (None, "status"):
            print("Default update source: GitHub")
            if os.path.lexists(path):
                print("Optional Forgejo source: " + read_private_source(path).origin)
            else:
                print("Optional Forgejo source: not configured")
        elif args.action == "github":
            if os.path.lexists(path):
                read_private_source(path)
                path.unlink()
            print("GitHub (default); saved private source removed.")
        else:
            origin = validate_private_origin(args.origin)
            if not sys.stdin.isatty():
                raise PrivateSourceError("Configure credentials from an interactive terminal")
            settings = {"origin": origin, "username": args.username,
                        "token": getpass.getpass("Forgejo read-only access token: ")}
            ForgejoSource(settings).verify_repository()
            save_private_source(path, settings)
            print("Optional Forgejo source configured; use sudo awtserver forgejo update.")
    except (OSError, ValueError, EOFError, KeyboardInterrupt, TypeError):
        print("ERROR: Private source configuration failed; existing program files unchanged.", file=sys.stderr)
        return 1
    return 0


def fetch_release(source_root: Path, *, revision=None, forgejo=False) -> tuple[Path, str]:
    """Extract only allowlisted files from the resolved or bootstrap-pinned commit."""
    if forgejo:
        if revision is not None:
            raise PrivateSourceError("Forgejo updates require a published stable release")
        command_install_guard()
        try:
            tag, commit, payload = read_private_source(PRIVATE_SOURCE).archive_latest(source_root)
        except (OSError, TypeError, UnicodeError, json.JSONDecodeError):
            raise PrivateSourceError("Private Forgejo source unavailable; GitHub will not be used") from None
        print("Forgejo stable release: " + tag)
    else:
        if revision is None:
            tag, commit = resolve_release()
            print("Stable release: " + tag)
        else:
            commit = revision
    if not isinstance(commit, str) or not COMMIT_SHA.fullmatch(commit):
        raise ValueError("Invalid source revision")
    if not forgejo:
        payload = _download(ARCHIVE + commit)
    source = source_root / "checkout"
    source.mkdir()
    required = {str(repository_file(p)): p for p in file_list()}
    found = set()
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        for entry in archive:
            parts = Path(entry.name).parts
            if len(parts) < 2:
                continue
            relative = Path(*parts[1:])
            if str(relative) not in required:
                continue
            if not entry.isfile() or entry.issym() or entry.islnk():
                raise ValueError("Unsafe downloaded source file")
            if entry.size > 1_000_000:
                raise ValueError("Oversized downloaded source file")
            target = source / required[str(relative)]
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(entry) as stream, target.open("xb") as output:
                shutil.copyfileobj(stream, output)
            found.add(str(relative))
    if found != set(required):
        raise ValueError("Downloaded source is incomplete")
    check_source(source)
    if forgejo:
        for name in ("awtserver", "awtserver_installer.py"):
            if "# AWTSERVER_EXPLICIT_FORGEJO_V1" not in (source / name).read_text(encoding="utf-8").splitlines():
                raise PrivateSourceError("Selected release predates explicit Forgejo update support; installed program preserved")
    return source, commit


def main(argv: list[str] | None = None, *, forgejo=False) -> int:
    parser = argparse.ArgumentParser(
        prog="awtserver installer",
        description="Manage only awtserver CLI files (no server service changes)")
    parser.add_argument("operation", choices=("install", "update", "uninstall", "status"),
                        nargs="?", default="install")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-vm", action="store_true",
                        help="Legacy option; service writes remain VM-only")
    args = parser.parse_args(argv)
    try:
        if forgejo and args.operation not in ("install", "update"):
            raise ValueError("Forgejo source applies only to install or update")
        if args.operation == "status":
            data = checked_install()
            print(f"Installed revision: {data['revision']}")
            return 0
        print(f"Action: {args.operation}; managed files only: {TARGET}, {LINK}")
        if not args.apply:
            if args.operation == "install":
                check_source()
            print("Preview only. No files changed.")
            return 0
        if args.operation == "install":
            if forgejo:
                with tempfile.TemporaryDirectory(prefix="awtserver-fetch-") as temp:
                    source, revision = fetch_release(Path(temp), forgejo=True)
                    install(source, revision=revision)
            else:
                install()
            print("Installed awtserver command.")
        elif args.operation == "uninstall":
            uninstall()
            print("Removed awtserver program only. Server data and configuration remain.")
        else:
            with tempfile.TemporaryDirectory(prefix="awtserver-fetch-") as temp:
                source, revision = (fetch_release(Path(temp), forgejo=True)
                                    if forgejo else fetch_release(Path(temp)))
                changed = update(source, revision=revision)
                print("Updated awtserver command." if changed else "Already up to date.")
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError,
            tarfile.TarError, urllib.error.URLError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
