#!/usr/bin/env bash
# Install only the awtserver CLI. No packages, cron, Docker or disk edits.
set -euo pipefail

operation=install
if [[ $# -eq 1 && "$1" == --update ]]; then
    operation=update
elif [[ $# -ne 0 ]]; then
    printf 'Usage: install.sh [--update]\n' >&2
    exit 1
fi

if [[ "$(id -u)" -ne 0 ]]; then
    printf 'Requires root; use: curl -fsSL https://raw.githubusercontent.com/dillacorn/awtserver/main/install.sh | sudo bash\n' >&2
    exit 1
fi

for tool in python3 curl mktemp; do
    command -v "$tool" >/dev/null || {
        printf 'Missing prerequisite: %s\n' "$tool" >&2
        exit 1
    }
done

workdir="$(mktemp -d /tmp/awtserver-bootstrap.XXXXXXXX)"
trap 'rm -rf -- "$workdir"' EXIT
chmod 700 "$workdir"

# Resolve the stable release tag once, including annotated tags.
# Never download executable files from a moving branch or tag.
revision="$(python3 -I -B - <<'PY'
import json
import re
import sys
import urllib.request

API = "https://api.github.com/repos/dillacorn/awtserver"

def _download(url, max_bytes):
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "awtserver-bootstrap"}),
        timeout=25,
    ) as response:
        raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("Release metadata exceeds download limit")
    return raw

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

tag, revision = resolve_release()
print("Stable release: " + tag, file=sys.stderr)
print(revision)
PY
)"

for file in awtserver.py awtserver_docs.py awtserver_installer.py; do
    curl -fLsS --proto '=https' --tlsv1.2 \
        "https://raw.githubusercontent.com/dillacorn/awtserver/${revision}/awtserver/${file}" \
        -o "$workdir/$file"
done

python3 -B - "$workdir" "$revision" "$operation" <<'PY'
import os
from pathlib import Path
import sys
import tempfile
sys.path.insert(0, sys.argv[1])
import awtserver_installer

with tempfile.TemporaryDirectory(prefix="awtserver-checkout-") as temp:
    source, commit = awtserver_installer.fetch_release(Path(temp), revision=sys.argv[2])
    if sys.argv[3] == "update":
        changed = awtserver_installer.update(source, revision=commit)
        print("Updated awtserver command." if changed else "Already up to date.")
    else:
        awtserver_installer.install(source, revision=commit)
        print("Installed awtserver command.")
print("Run: awtserver  |  sudo awtserver update  |  sudo awtserver uninstall")
PY
