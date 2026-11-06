#!/usr/bin/env python3
"""File a Blossom NVBug from K8S monitor alert lines.

Usage:
    python file_blossom_bug.py [--dry-run]

Paste alert lines like:
    - Node a4u8g-0116.ipp2u1.colossus (L4) GPU count decreased: 8 -> 7.
    - Node w2u1g-lc-0029.ipp2a1.colossus (gr100-ts1) UNAVAILABLE.

Then press Enter on an empty line to submit.

Environment variables:
    NVBUGS_API_TOKEN  - Bearer token for NVBugs API (required, auto-loaded from .env)
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path


BASE_URL = "https://prod.api.nvidia.com/int/nvbugs/api"

# --- .env / token ---

def _load_dotenv():
    for candidate in [Path.cwd() / ".env", Path(__file__).resolve().parents[3] / ".env"]:
        if candidate.is_file():
            with open(candidate) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    os.environ.setdefault(key.strip(), val.strip())
            break


def _token():
    t = os.environ.get("NVBUGS_API_TOKEN", "")
    if not t:
        print("Error: NVBUGS_API_TOKEN not set. Add it to .env or export it.", file=sys.stderr)
        sys.exit(1)
    return t


def _post(path, payload):
    url = f"{BASE_URL}/{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            ct = resp.headers.get("Content-Type", "")
            raw = resp.read()
            if "application/json" in ct:
                return json.loads(raw)
            return raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        print(f"HTTP {exc.code}: {body[:500]}", file=sys.stderr)
        sys.exit(1)


# --- Alert parsing ---

GPU_DECREASED_RE = re.compile(
    r"Node\s+(?:<[^|]+\|)?(?P<node>\S+?)>?\s+"
    r"\((?P<gpu_type>[^)]+)\)\s+"
    r"GPU count decreased:\s*(?P<old>\d+)\s*->\s*(?P<new>\d+)"
)

UNAVAILABLE_RE = re.compile(
    r"Node\s+(?:<[^|]+\|)?(?P<node>\S+?)>?\s+"
    r"\((?P<gpu_type>[^)]+)\)\s+"
    r"UNAVAILABLE"
)


def parse_alerts(text):
    unavailable = []
    gpu_decreased = []
    for line in text.strip().splitlines():
        line = line.strip().lstrip("-").strip()
        if not line:
            continue
        m = UNAVAILABLE_RE.search(line)
        if m:
            unavailable.append({"node": m.group("node"), "gpu_type": m.group("gpu_type")})
            continue
        m = GPU_DECREASED_RE.search(line)
        if m:
            gpu_decreased.append({
                "node": m.group("node"),
                "gpu_type": m.group("gpu_type"),
                "old": m.group("old"),
                "new": m.group("new"),
            })
            continue
        print(f"[WARN] Could not parse line: {line}", file=sys.stderr)
    return unavailable, gpu_decreased


def short_name(fqdn):
    return fqdn.split(".")[0]


# --- Bug construction ---

def build_synopsis(unavailable, gpu_decreased):
    parts = []
    if unavailable:
        names = "/".join(short_name(a["node"]) for a in unavailable)
        verb = "are down" if len(unavailable) > 1 else "is down"
        parts.append(f"{names} {verb}")
    if gpu_decreased:
        names = "/".join(short_name(a["node"]) for a in gpu_decreased)
        verb = "have GPU count drop" if len(gpu_decreased) > 1 else "has GPU count drop"
        parts.append(f"{names} {verb}")
    return f"[sw-tensorrt] [Blossom] {' and '.join(parts)}"


def build_description(unavailable, gpu_decreased):
    lines = ["Hi Blossom team,", ""]
    if unavailable:
        lines.append("The following machines are down:")
        for a in unavailable:
            lines.append(f"   - Node {a['node']} ({a['gpu_type']}) UNAVAILABLE.")
        lines.append("")
    if gpu_decreased:
        lines.append("The following machines have GPU count drop:")
        for a in gpu_decreased:
            lines.append(f"   - Node {a['node']} ({a['gpu_type']}) GPU count decreased: {a['old']} -> {a['new']}.")
        lines.append("")
    lines.append("")
    lines.append("Could you take a look? Thanks!")
    return "<br>".join(lines)


def build_bug_payload(synopsis, description):
    return {
        "Synopsis": synopsis,
        "Description": description,
        "ModuleInfo": {"Key": 22291, "Value": "IPP - Blossom Support"},
        "BugAction": {"Key": 34, "Value": "Dev - Open - To fix"},
        "Priority": {"Key": 340, "Value": "Unprioritized"},
        "Severity": {"Key": 70, "Value": "7-Task Tracking"},
        "Disposition": {"Key": 41, "Value": "Open issue"},
        "Origin": "Dev Automated Testing",
        "CustomKeywords": "blossom_cust_trt",
        "BusinessUnits": "GPU/Desktop, Tesla, Data Center Systems",
        "BugType": "Software",
        "BugTypeID": 6,
        "ApplicationDivisionID": 1,
        "CCUsers": [
            {"Value": "MENGZEW"},
            {"Value": "AMARDEEPS"},
            {"Value": "ANSSHUKLA"},
            {"Value": "EWORK"},
            {"Value": "SHKADAM"},
            {"Value": "YANCHAOL"},
            {"Value": "YIQINGY"},
            {"Value": "YUEXIANGZ"},
            {"Value": "ZHANRUIS"},
        ],
    }


# --- Main ---

def main():
    _load_dotenv()

    dry_run = "--dry-run" in sys.argv

    if not sys.stdin.isatty():
        alert_text = sys.stdin.read()
    else:
        print("Paste alert lines below (press Enter on an empty line to finish):")
        lines = []
        while True:
            try:
                line = input()
            except EOFError:
                break
            if line.strip() == "" and lines:
                break
            lines.append(line)
        alert_text = "\n".join(lines)

    unavailable, gpu_decreased = parse_alerts(alert_text)
    if not unavailable and not gpu_decreased:
        print("No valid alert lines found.")
        sys.exit(0)

    synopsis = build_synopsis(unavailable, gpu_decreased)
    description = build_description(unavailable, gpu_decreased)
    bug = build_bug_payload(synopsis, description)

    print(f"\nSynopsis: {synopsis}")
    print(f"\nDescription:\n{description}")

    if dry_run:
        print("\n[Dry run] Full payload:")
        print(json.dumps(bug, indent=2))
        return

    print("\nSubmitting bug...")
    data = _post("bug/SaveBug", bug)
    if isinstance(data, dict):
        if data.get("IsSuccess"):
            bug_id = data.get("ReturnValue", "unknown")
            print(f"\nBug created: {bug_id}")
            print(f"  URL: https://nvbugspro.nvidia.com/bug/{bug_id}")
        else:
            print(f"Error: {data.get('ErrorMessage', 'Unknown error')}", file=sys.stderr)
            sys.exit(1)
    else:
        print(data)


if __name__ == "__main__":
    main()
