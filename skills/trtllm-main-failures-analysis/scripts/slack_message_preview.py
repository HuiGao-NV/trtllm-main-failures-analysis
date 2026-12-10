#!/usr/bin/env python3
"""Update saved Slack case-name previews; validate without sending any message."""
from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path

ROUND_MESSAGE_LIMIT = 3500
CASE_NAMES_LIMIT = 400


def _short_case_name(name: str) -> str:
    file, separator, test = name.partition("::")
    return file.rsplit("/", 1)[-1] + separator + test



def case_names_preview(members: list[dict]) -> str:
    """Show real case identifiers without directory prefixes, bounded for Slack."""
    names = list(dict.fromkeys(" ".join(_short_case_name(member["entity_name"]).split())
                               for member in members))
    value = "; ".join(names)
    if len(html.escape(value, quote=False)) <= CASE_NAMES_LIMIT:
        return html.escape(value, quote=False)
    value = value[:CASE_NAMES_LIMIT - 1]
    while len(html.escape(value, quote=False)) > CASE_NAMES_LIMIT - 1:
        value = value[:-1]
    return html.escape(value, quote=False) + "…"



def validate_round_message(message: str, groups: dict) -> None:
    if not message.strip() or len(message) > ROUND_MESSAGE_LIMIT:
        raise ValueError(f"Round message must contain 1–{ROUND_MESSAGE_LIMIT} characters")
    expected = [group["group_id"] for group in groups["groups"]]
    actual = re.findall(r"^\*(G\d+)\.\s", message, re.M)
    if len(actual) != len(expected) or set(actual) != set(expected):
        raise ValueError("Round message must contain exactly one block for every notification group")

    blocks = re.split(r"(?=^\*G\d+\.\s)", message, flags=re.M)
    for group in groups["groups"]:
        preview = group.get("case_names_preview")
        if preview is None:
            continue
        block = next(b for b in blocks if re.match(r"^\*" + re.escape(group["group_id"]) + r"\.\s", b))
        names = re.findall(r"^• \*Cases:\* (.+)$", block, re.M)
        if names != [preview] or len(preview) > CASE_NAMES_LIMIT:
            raise ValueError("Every group must include its case-name preview (at most 400 characters)")



def preview_message(message: str, index: dict) -> tuple[str, dict]:
    groups = index.get('groups')
    if not isinstance(groups, list) or not groups:
        raise ValueError('Grouping index must contain a nonempty groups array')
    previews = []
    for group in groups:
        if not re.fullmatch(r'G[1-9][0-9]*', str(group.get('group_id', ''))):
            raise ValueError('Invalid group ID')
        members = group.get('members')
        if not isinstance(members, list) or not members or any(
                not isinstance(m.get('entity_name'), str) or not m['entity_name'].strip() for m in members):
            raise ValueError('Every group requires actual member entity names')
        previews.append({**group, 'case_names_preview': case_names_preview(members)})
    expected = [group['group_id'] for group in previews]
    actual = re.findall(r'^\*(G\d+)\.\s', message, re.M)
    if len(set(expected)) != len(expected) or sorted(actual) != sorted(expected):
        raise ValueError('Message must contain exactly one block per supplied group')
    blocks = re.split(r'(?=^\*G\d+\.\s)', message, flags=re.M)
    for group in previews:
        position = next(i for i, block in enumerate(blocks)
                        if re.match(r'^\*' + re.escape(group['group_id']) + r'\.\s', block))
        block = blocks[position]
        line = '• *Cases:* ' + group['case_names_preview']
        matches = re.findall(r'^• \*Cases:\*.*$', block, re.M)
        if len(matches) > 1:
            raise ValueError('Group contains duplicate Cases lines')
        if matches:
            block = re.sub(r'^• \*Cases:\*.*$', lambda _: line, block, count=1, flags=re.M)
        else:
            header, separator, rest = block.partition('\n')
            block = header + '\n' + line + ('\n' + rest if separator else '\n')
        blocks[position] = block
    result = ''.join(blocks)
    updated = {**index, 'groups': previews}
    # Refuse over-budget messages before writing; keep all original findings/actions.
    validate_round_message(result, updated)
    return result, updated


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--groups-json', type=Path, required=True)
    parser.add_argument('--message-file', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    message, _ = preview_message(args.message_file.read_text(), json.loads(args.groups_json.read_text()))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(message)
    print(json.dumps({'out': str(args.out), 'characters': len(message), 'sent': False}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
