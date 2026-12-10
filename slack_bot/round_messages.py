"""Group every analyzed round case for a single subscriber message."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

log = logging.getLogger("slack_bot.round_messages")
from .skill_scripts import load_skill_script

_preview = load_skill_script('slack_message_preview')
ROUND_MESSAGE_LIMIT = _preview.ROUND_MESSAGE_LIMIT
CASE_NAMES_LIMIT = _preview.CASE_NAMES_LIMIT
case_names_preview = _preview.case_names_preview
def validate_round_message(message: str, grouped: dict, *, require_summary_fields=False) -> None:
    _preview.validate_round_message(message, grouped)
    if not require_summary_fields:
        return
    headings = list(re.finditer(r"(?m)^\*(G\d+)\.[^\n]*\*\s*$", message))
    for index, heading in enumerate(headings):
        block = message[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(message)]
        for field in ['Introducing PRs', 'Fix PR', 'Reason']:
            if not re.search(r'(?m)^• \*' + re.escape(field) + r':\*[^\S\n]*\S[^\n]*$', block):
                raise ValueError(f"{heading[1]} requires a nonempty {field} field")


def _pr_reference(value) -> str:
    if isinstance(value, dict):
        value = value.get('pr') or value.get('number') or value.get('url')
    match = re.fullmatch(r'(?:https://github\.com/NVIDIA/TensorRT-LLM/pull/|#)?([1-9][0-9]*)', str(value or ''))
    return match[1] if match else ''


def problem_summary_lines(grouped: dict) -> list[str]:
    """Render evidence-backed PR roles separately from victim PR/build lists."""
    lines = ['## Problem summaries', '',
             '| Group | Failed cases / platforms | Introducing / conflicting PRs | Fix PR / status | Failure reason |',
             '|---|---|---|---|---|']
    clean = lambda value: ' '.join(str(value).split()).replace('|', '\\|')
    link = lambda pr: f'[#{pr}](https://github.com/NVIDIA/TensorRT-LLM/pull/{pr})'
    for group in grouped['groups']:
        introducing, fixes, reasons, case_labels = [], {}, [], []
        for member in group['members']:
            case_labels.append(f"`{clean(member['entity_name'])}` ({clean(member.get('platform') or 'stage')})")
            records = [member]
            for path in member.get('grouping_evidence', []):
                records += [rec for rec in _records(Path(path))
                            if rec.get('entity_name', member['entity_name']) == member['entity_name']
                            and rec.get('platform', member.get('platform')) == member.get('platform')]
            for record in records:
                for field in ['failed_cases', 'recovered_cases', 'cases']:
                    values = record.get(field, [])
                    if isinstance(values, list):
                        for value in values:
                            name = value.get('entity_name') if isinstance(value, dict) else value
                            if isinstance(name, str) and name:
                                case_labels.append('`' + clean(name) + '`')
                for role, fields in [('early', ['early_pr', 'early_commit']),
                                     ('late', ['late_pr', 'late_commit']),
                                     ('introducing', ['attributed_pr', 'introducing_pr', 'culprit_pr'])]:
                    for field in fields:
                        pr = _pr_reference(record.get(field))
                        if pr:
                            introducing.append(link(pr) + f' ({role})')
                for field in ['fix_pr', 'fix_pr_url', 'fix_commit']:
                    pr = _pr_reference(record.get(field)) if field != 'fix_commit' or isinstance(record.get(field), dict) else ''
                    if pr:
                        merged = record.get('fix_merged') is True or record.get('fix_pr_merged') is True or record.get('fix_verified_on_main')
                        status = 'merged; executed recovery checked separately' if merged else record.get('fix_pr_state') or 'status not established'
                        fixes.setdefault(pr, str(status))
                # Resolve SHAs through generated commit evidence; never infer
                # causal PRs from the failing execution's MR number.
                directory = Path(member['case_dir']) if member.get('case_dir') else None
                shas = {record.get(field) for field in ['early_commit', 'late_commit', 'attributed_commit', 'fix_commit']
                        if isinstance(record.get(field), str)}
                if directory and shas:
                    for path in directory.glob('problem_commits*.json'):
                        try:
                            commits = json.loads(path.read_text()).get('commits', [])
                        except (OSError, ValueError, AttributeError):
                            continue
                        for commit in commits:
                            pr = _pr_reference(commit)
                            if not pr or commit.get('sha') not in shas:
                                continue
                            role = commit.get('role', '')
                            if role in {'early', 'late', 'culprit', 'introducing'}:
                                introducing.append(link(pr) + f' ({role})')
                            elif role in {'fix', 'proposed_fix'}:
                                fixes[pr] = ('merged; executed recovery checked separately' if commit.get('pr_merged')
                                             else 'proposed/not merged; current PR state not established')
                reason = next((record.get(key) for key in ['reasoning', 'failure_reason', 'root_cause', 'cause', 'analysis']
                               if isinstance(record.get(key), str) and record[key].strip()), '')
                if reason:
                    reasons.append(reason if len(reason) <= 600 else reason[:599] + '…')
        unique = lambda values: '; '.join(dict.fromkeys(values))
        cases = unique(case_labels)
        lines.append('| ' + ' | '.join([group['group_id'], cases,
                     clean(unique(introducing) or 'Not identified'),
                     clean('; '.join(link(pr) + ' — ' + status for pr, status in fixes.items()) or 'Not identified'),
                     clean(unique(reasons) or 'Failure reason not established; see investigation status below.')]) + ' |')
    return lines + ['']


def _records(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        log.warning("Cannot read notification grouping evidence: %s", path)
        return []
    records = data if isinstance(data, list) else data.get("results", [data]) if isinstance(data, dict) else []
    return [record for record in records if isinstance(record, dict)] if isinstance(records, list) else []


def _signature(record: dict) -> str:
    value = record.get("error_signature") or record.get("full_error")
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"0x[0-9a-fA-F]+", "<address>", value).split())






def notification_groups(results: list[dict], directory: Path) -> dict:
    """Match verified signatures across platforms; missing/conflicting evidence stays separate."""
    consolidated = directory / "analyses_for_groups.json"
    shared = _records(consolidated) if consolidated.is_file() else []
    groups = {}
    for index, case in enumerate(results):
        name, platform = case["entity_name"], case.get("platform")
        records, evidence = [], []
        if case.get("status") == "completed":
            if _signature(case):
                records.append(case)
            case_dir = Path(case["case_dir"]) if case.get("case_dir") else None
            if case_dir:
                for path in sorted(case_dir.glob("analysis*.json")):
                    matches = [r for r in _records(path)
                               if r.get("entity_name", name) == name and r.get("platform", platform) == platform]
                    records.extend(matches)
                    if matches:
                        evidence.append(str(path))
            if not any(_signature(record) for record in records):
                fallback = [r for r in shared if r.get("entity_name") == name and r.get("platform") == platform]
                records.extend(fallback)
                if fallback:
                    evidence.append(str(consolidated))
        signatures = {_signature(record) for record in records if _signature(record)}
        # Contradictory or absent signatures cannot justify merging cases.
        signature = next(iter(signatures)) if len(signatures) == 1 else ""
        key = ("error", signature) if signature else ("unverified", index)
        if key not in groups:
            groups[key] = {"group_id": f"G{len(groups) + 1}", "error_signature": signature,
                           "verified": bool(signature), "members": []}
        groups[key]["members"].append({**case, "grouping_evidence": evidence})
    for group in groups.values():
        group["case_names_preview"] = case_names_preview(group["members"])
    return {"case_count": len(results), "group_count": len(groups), "groups": list(groups.values())}
