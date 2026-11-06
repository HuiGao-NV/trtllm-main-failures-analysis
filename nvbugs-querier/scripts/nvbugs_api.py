#!/usr/bin/env python3
"""NVBugs REST API CLI.

Usage:
    nvbugs_api.py <command> [options]

Env vars (auto-loaded from .env):
    NVBUGS_API_TOKEN – Bearer token for NVBugs API (required)

Commands:
    get-bug         Get single bug details
    search-bugs     Search bugs with field filters
    create-bug      Create a new bug from a template
    comment-bug     Add a comment to a bug
    close-bug       Close a bug (with optional comment)
    update-bug      Update specific fields on a bug
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path


BASE_URL = "https://prod.api.nvidia.com/int/nvbugs/api"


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


def _get(path):
    """GET a JSON endpoint."""
    url = f"{BASE_URL}/{path}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {_token()}",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        print(f"HTTP {exc.code}: {body[:500]}", file=sys.stderr)
        sys.exit(1)


def _post(path, payload):
    """POST JSON to an endpoint."""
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


def _out(data):
    if isinstance(data, (dict, list)):
        json.dump(data, sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        print(data)


def _strip_html(text):
    """Minimal HTML tag stripping."""
    import re
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    return text.strip()


NVBUGS_URL = "https://nvbugspro.nvidia.com/bug"


def _bug_url(bug_id):
    return f"{NVBUGS_URL}/{bug_id}"


def _val(bug, key):
    """Extract display value from a bug field (handles dict/list/scalar)."""
    v = bug.get(key)
    if v is None:
        return ""
    if isinstance(v, dict):
        return v.get("Value", v.get("Name", str(v)))
    if isinstance(v, list):
        return ", ".join(x.get("Value", str(x)) for x in v[:5]) if v else ""
    return str(v)


# ---- Commands ----

SUMMARY_FIELDS = [
    ("BugId", "Bug ID"),
    ("Synopsis", "Synopsis"),
    ("BugAction", "Status"),
    ("Priority", "Priority"),
    ("ModuleInfo", "Module"),
    ("Disposition", "Disposition"),
    ("Origin", "Origin"),
    ("Regression", "Regression"),
    ("RequestDate", "Created"),
    ("FixedDate", "Fixed"),
    ("DaysOpen", "Days Open"),
    ("CustomKeywords", "Keywords"),
]


def _print_bug_summary(bug, include_description=True):
    """Print a human-readable bug summary."""
    for field, label in SUMMARY_FIELDS:
        val = _val(bug, field)
        if val:
            print(f"  {label:<14s}: {val}")
            if field == "BugId":
                print(f"  {'URL':<14s}: {_bug_url(val)}")

    # ARB
    arb = _val(bug, "ARB")
    if arb:
        print(f"  {'ARB':<14s}: {arb}")

    # Submitted by / Assigned to (try multiple field names)
    for name_field, label in [("SubmitterNTAccount", "Submitted By"),
                               ("AssignedEngineerNTAccount", "Assigned To")]:
        v = _val(bug, name_field)
        if v:
            print(f"  {label:<14s}: {v}")

    if include_description:
        desc = bug.get("DescriptionPlainTextReadOnly") or bug.get("Description", "")
        if desc:
            desc = _strip_html(desc)
            if len(desc) > 500:
                desc = desc[:500] + "..."
            print(f"  {'Description':<14s}: {desc}")
    print()


def cmd_get_bug(args):
    data = _get(f"bug/GetBug/{args.bug_id}")
    if not data.get("IsSuccess"):
        print(f"Error: {data.get('ErrorMessage', 'Unknown error')}", file=sys.stderr)
        sys.exit(1)
    bug = data["ReturnValue"]

    if args.json:
        _out(bug)
    else:
        print(f"=== Bug {args.bug_id} ({_bug_url(args.bug_id)}) ===")
        _print_bug_summary(bug)


def cmd_search_bugs(args):
    filters = []
    filter_map = {
        "synopsis": "Synopsis",
        "description": "Description",
        "module": "ModuleName",
        "status": "BugAction",
        "severity": "BugSeverity",
        "priority": "BugPriority",
        "keywords": "CustomKeyword",
        "disposition": "Disposition",
        "submitter": "BugRequesterFullName",
        "assignee": "BugEngineerFullName",
        "arb": "ActionReqByFullName",
    }

    for arg_name, field_name in filter_map.items():
        val = getattr(args, arg_name, None)
        if val:
            filters.append({"FieldName": field_name, "FieldValue": val})

    if not filters:
        print("Error: at least one search filter is required.", file=sys.stderr)
        sys.exit(1)

    all_bugs = []
    limit = args.limit
    page = 1
    while True:
        data = _post(f"Search/GetBugs?page={page}&limit=100", filters)
        if not data.get("IsSuccess"):
            print(f"Error: {data.get('ErrorMessage', 'Unknown error')}", file=sys.stderr)
            sys.exit(1)

        bugs = data.get("ReturnValue", [])
        total = data.get("TotalCount", 0)
        all_bugs.extend(bugs)

        if len(all_bugs) >= total or len(all_bugs) >= limit:
            break
        page += 1
        if page > 50:
            break

    all_bugs = all_bugs[:limit]

    if args.json:
        _out(all_bugs)
    else:
        print(f"Found {data.get('TotalCount', 0)} bugs total, showing {len(all_bugs)}:\n")
        for bug in all_bugs:
            bug_id = bug.get('BugId', '?')
            print(f"--- Bug {bug_id} ({_bug_url(bug_id)}) ---")
            _print_bug_summary(bug, include_description=False)


def cmd_create_bug(args):
    """Create a new bug from a template."""
    # Load template
    templates_file = Path(__file__).parent.parent / "references" / "bug-templates.json"
    if not templates_file.exists():
        print(f"Error: templates file not found at {templates_file}", file=sys.stderr)
        sys.exit(1)

    with open(templates_file) as f:
        templates = json.load(f)

    if args.template not in templates:
        print(f"Error: unknown template '{args.template}'. Available: {', '.join(templates.keys())}", file=sys.stderr)
        sys.exit(1)

    bug = {k: v for k, v in templates[args.template].items() if not k.startswith("_")}

    # Override with CLI args
    if args.synopsis:
        bug["Synopsis"] = args.synopsis
    if args.description:
        bug["Description"] = args.description
    if args.keywords:
        bug["CustomKeywords"] = args.keywords

    if not bug.get("Synopsis"):
        print("Error: --synopsis is required", file=sys.stderr)
        sys.exit(1)

    if args.dry_run:
        print("Dry run — would create bug draft with:")
        _out(bug)
        return

    # Note: do NOT set IsSubmitted=False — the NVBugs .NET API cannot parse
    # JSON booleans in this field, causing "Invalid or no request payload" errors.
    # Omitting it creates a submitted bug; the API does not support draft creation.
    bug.pop("IsSubmitted", None)

    data = _post("bug/SaveBug", bug)
    if isinstance(data, dict):
        if data.get("IsSuccess"):
            # ReturnValue is the bug ID (int), not a dict
            bug_id = data.get("ReturnValue", "unknown")
            print(f"Bug created: {bug_id}")
            print(f"  URL: https://nvbugspro.nvidia.com/bug/{bug_id}")
        else:
            print(f"Error: {data.get('ErrorMessage', 'Unknown error')}", file=sys.stderr)
            sys.exit(1)
    else:
        print(data)


def cmd_comment_bug(args):
    """Add a comment to a bug."""
    payload = {
        "Text": args.text,
        "Notification": not args.no_notify,
    }
    data = _post(f"bug/Comments/{args.bug_id}", payload)
    if isinstance(data, dict) and data.get("Status") == "OK":
        print(f"Comment added to bug {args.bug_id} ({_bug_url(args.bug_id)})")
    else:
        print(f"Response: {data}")


def cmd_close_bug(args):
    """Close a bug: get → optionally comment → set status → save."""
    # Get current bug
    data = _get(f"bug/GetBug/{args.bug_id}")
    if not data.get("IsSuccess"):
        print(f"Error fetching bug: {data.get('ErrorMessage', 'Unknown error')}", file=sys.stderr)
        sys.exit(1)

    bug = data["ReturnValue"]
    current_status = _val(bug, "BugAction")
    print(f"Bug {args.bug_id} ({_bug_url(args.bug_id)})")
    print(f"Current status: {current_status}")

    if "Closed" in current_status:
        print(f"Bug {args.bug_id} is already closed.")
        return

    # Set to closed
    bug["BugAction"] = {"Key": 279, "Value": "Dev - Closed - Verified"}
    # Clear ARB when closing
    bug["ARB"] = []
    bug["ARBNTAccount"] = []
    bug["ARBEmailID"] = []

    if args.dry_run:
        print("Dry run — would close bug with BugAction = Dev - Closed - Verified")
        print("Dry run — would clear ARB")
        if args.comment:
            print(f"Dry run — would add comment: {args.comment}")
        return

    # Add comment if provided (only after dry-run check)
    notify = not args.no_notify
    if args.comment:
        comment_payload = {"Text": args.comment, "Notification": notify}
        _post(f"bug/Comments/{args.bug_id}", comment_payload)
        print(f"Comment added.")

    result = _post("bug/SaveBug", bug)
    if isinstance(result, dict) and result.get("IsSuccess"):
        print(f"Bug {args.bug_id} closed successfully. ({_bug_url(args.bug_id)})")
    else:
        err = result.get("ErrorMessage", str(result)) if isinstance(result, dict) else str(result)
        print(f"Error closing bug: {err}", file=sys.stderr)
        sys.exit(1)


def cmd_update_bug(args):
    """Update specific fields on a bug."""
    data = _get(f"bug/GetBug/{args.bug_id}")
    if not data.get("IsSuccess"):
        print(f"Error fetching bug {args.bug_id} ({_bug_url(args.bug_id)}): {data.get('ErrorMessage', 'Unknown error')}", file=sys.stderr)
        sys.exit(1)

    bug = data["ReturnValue"]

    if args.status:
        bug["BugAction"] = {"Value": args.status}
    if args.synopsis:
        bug["Synopsis"] = args.synopsis
    if args.keywords:
        bug["CustomKeywords"] = args.keywords
    if args.priority:
        bug["Priority"] = {"Value": args.priority}

    if args.dry_run:
        print("Dry run — would update bug with:")
        for k in ["BugAction", "Synopsis", "CustomKeywords", "Priority"]:
            if k in bug:
                print(f"  {k}: {bug[k]}")
        return

    result = _post("bug/SaveBug", bug)
    if isinstance(result, dict) and result.get("IsSuccess"):
        print(f"Bug {args.bug_id} updated successfully. ({_bug_url(args.bug_id)})")
    else:
        err = result.get("ErrorMessage", str(result)) if isinstance(result, dict) else str(result)
        print(f"Error updating bug: {err}", file=sys.stderr)
        sys.exit(1)


# ---- CLI ----

def main():
    _load_dotenv()

    parser = argparse.ArgumentParser(description="NVBugs REST API CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    # get-bug
    p = sub.add_parser("get-bug", help="Get single bug details")
    p.add_argument("bug_id", type=int, help="Bug ID")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=cmd_get_bug)

    # search-bugs
    p = sub.add_parser("search-bugs", help="Search bugs with filters")
    p.add_argument("--synopsis", help="Synopsis contains (supports * wildcard)")
    p.add_argument("--description", help="Description contains")
    p.add_argument("--module", help="Module name (supports OR, e.g. 'TensorRT - TRT_LLM OR TensorRT - CASK')")
    p.add_argument("--status", help="Bug action/status (e.g. 'Dev - Open - To fix', supports NOT/OR/*)")
    p.add_argument("--severity", help="Bug severity")
    p.add_argument("--priority", help="Bug priority (e.g. 'P0-Must have')")
    p.add_argument("--keywords", help="Custom keywords (supports AND/OR/NOT/*)")
    p.add_argument("--disposition", help="Disposition (e.g. 'Open issue')")
    p.add_argument("--submitter", help="Requester full name (e.g. 'Abby Wei')")
    p.add_argument("--assignee", help="Engineer full name (e.g. 'Abby Wei')")
    p.add_argument("--arb", help="Action Required By full name (e.g. 'Abby Wei')")
    p.add_argument("--limit", type=int, default=50, help="Max results (default: 50)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.set_defaults(func=cmd_search_bugs)

    # create-bug
    p = sub.add_parser("create-bug", help="Create a bug from a template")
    p.add_argument("--template", required=True, choices=["blossom", "trt", "trt-llm"],
                   help="Bug template to use")
    p.add_argument("--synopsis", help="Bug synopsis/title")
    p.add_argument("--description", help="Bug description (overrides template default)")
    p.add_argument("--keywords", help="Custom keywords")
    p.add_argument("--dry-run", action="store_true", help="Show what would be created without submitting")
    p.set_defaults(func=cmd_create_bug)

    # comment-bug
    p = sub.add_parser("comment-bug", help="Add a comment to a bug")
    p.add_argument("bug_id", type=int, help="Bug ID")
    p.add_argument("--text", required=True, help="Comment text")
    p.add_argument("--no-notify", action="store_true", help="Suppress notification")
    p.set_defaults(func=cmd_comment_bug)

    # close-bug
    p = sub.add_parser("close-bug", help="Close a bug")
    p.add_argument("bug_id", type=int, help="Bug ID")
    p.add_argument("--comment", help="Optional closing comment")
    p.add_argument("--no-notify", action="store_true", help="Suppress notification on comment")
    p.add_argument("--dry-run", action="store_true", help="Show what would happen without closing")
    p.set_defaults(func=cmd_close_bug)

    # update-bug
    p = sub.add_parser("update-bug", help="Update fields on a bug")
    p.add_argument("bug_id", type=int, help="Bug ID")
    p.add_argument("--status", help="New BugAction value")
    p.add_argument("--synopsis", help="New synopsis")
    p.add_argument("--keywords", help="New custom keywords")
    p.add_argument("--priority", help="New priority")
    p.add_argument("--dry-run", action="store_true", help="Show what would change without saving")
    p.set_defaults(func=cmd_update_bug)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
