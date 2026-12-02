"""Check the pinned MCP wheels against PyPI release metadata.

Development/CI only. No host inventory, credentials or production data sent.
Known published vulnerabilities, yanked/missing artifacts, unexpected metadata
or a failed lookup block the acceptance step. Not proof of absence of flaws.
"""
import concurrent.futures
import json
from pathlib import Path
import re
import sys
from urllib.request import urlopen

LOCK = Path(__file__).resolve().parents[2] / "docs/agent/requirements-mcp-debian12.txt"
LINE = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9_.-]*)==([0-9][a-zA-Z0-9.!+_-]*) --hash=sha256:([a-f0-9]{64})")
MAX_METADATA = 4 * 1024 * 1024


def check(entry):
    name, version, digest = entry
    try:
        with urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=12) as response:
            if response.geturl() != f"https://pypi.org/pypi/{name}/{version}/json":
                raise ValueError("Unexpected redirect")
            raw = response.read(MAX_METADATA + 1)
        if len(raw) > MAX_METADATA:
            raise ValueError("Metadata exceeds limit")
        data = json.loads(raw)
        matches = [item for item in data["urls"]
                   if item["digests"]["sha256"] == digest
                   and item["packagetype"] == "bdist_wheel"
                   and item["filename"].endswith(".whl")]
        if len(matches) != 1 or matches[0]["yanked"] is not False:
            raise ValueError("Pinned wheel missing, ambiguous or yanked")
        vulnerabilities = data["vulnerabilities"]
        if type(vulnerabilities) is not list:
            raise ValueError("Invalid advisory metadata")
        active = [v for v in vulnerabilities if not v.get("withdrawn")]
        if active:
            return name, False, "published vulnerability present"
        return name, True, "artifact and advisory metadata verified"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return name, False, "release metadata unavailable or inconsistent"


def main():
    entries = []
    for line in LOCK.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        match = LINE.fullmatch(line)
        if not match:
            raise ValueError("Unexpected lock syntax")
        entries.append(match.groups())
    if len(entries) != 28 or len({e[0] for e in entries}) != len(entries):
        raise ValueError("Unexpected dependency set")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(check, entries))
    for name, ok, message in results:
        print(("PASS" if ok else "FAIL") + ": " + name + ": " + message)
    if not all(ok for _, ok, _ in results):
        return 1
    print("PASS: 28 pinned wheel hashes checked against PyPI, no active published advisories reported")
    return 0


if __name__ == "__main__":
    sys.exit(main())
