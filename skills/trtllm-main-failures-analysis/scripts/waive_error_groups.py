"""Group verified errors, share a tracking bug, and submit missing waive PRs.

Used by ensure_waive_bugs.py; no service imports or external writes on dry-run.
"""
import fcntl
import hashlib
import json
from pathlib import Path
import re


def signature(analysis):
    # An explicit, evidence-based signature enables grouping across tests and
    # platforms. Otherwise merge only essentially identical full errors.
    value = analysis.get('error_signature') or analysis.get('full_error', '')
    value = re.sub(r'0x[0-9a-fA-F]+', '<address>', value)
    return ' '.join(value.split())


def collect_known(core, action, analysis, executions, registry):
    ids = []
    for obj in (action, analysis):
        for field in ('associated_bug_ids', 'confirmed_matching_bug_ids', 'waive_bugs', 'bug_id', 'bug_url'):
            ids += core.bug_ids(obj.get(field))
    for item in action.get('actions', []):
        for field in ('bug_id', 'bug_url', 'url'):
            ids += core.bug_ids(item.get(field))
    for exe in executions:
        ids += core.bug_ids(exe.get('waive_bug_url'))
        ids += core.bug_ids(exe.get('bug_links', []))
    ids += core.bug_ids(registry.get(core.key(action), {}).get('bug_ids', []))
    return set(ids)


def handle_group(core, members, backend, state, save, apply, requester, out):
    sig = signature(members[0][1])
    gid = 'trtllm-error-'+hashlib.sha256(('main\n'+sig).encode()).hexdigest()[:24]
    saved = state.setdefault('groups', {}).setdefault(gid, {})
    registry = state['cases']
    result = {'group_id': gid, 'error_signature': sig, 'bug_ids': saved.get('bug_ids', []),
              'members': [{'entity_name': a['entity_name'], 'platform': a.get('platform')}
                          for a, _, _ in members], 'created': False}
    directory = Path(out).parent/'error-groups'/gid
    directory.mkdir(parents=True, exist_ok=True)

    def receipt(name, data):
        core.atomic_json(directory/name, data)

    try:
        group_analysis = dict(members[0][1])
        group_analysis['reasoning'] = '\n\n'.join(
            f"Case: {a['entity_name']} ({a.get('platform')})\n{n.get('reasoning', '')}"
            for a, n, _ in members)
        group_analysis['full_error'] = '\n\n'.join(
            f"{a['entity_name']} ({a.get('platform')}):\n{n.get('full_error', '')}"
            for a, n, _ in members)
        group_analysis['evidence_files'] = [p for _, n, _ in members for p in n.get('evidence_files', [])]
        all_executions = [e for _, _, es in members for e in es]
        if not sig or any(not analysis.get('full_error', '').strip() for _, analysis, _ in members):
            return dict(result, status='missing-full-error')
        # No external mutation until every member has a successful live check.
        checks, known = [], set(core.bug_ids(saved.get('bug_ids', [])))
        for action, analysis, executions in members:
            if not executions or any(not executions[0].get(n) for n in ('job', 'build', 'stage')):
                return dict(result, status='missing-execution-evidence')
            check = backend.waive_check(action['entity_name'], executions[0]['stage'], action.get('platform') or '')
            if not isinstance(check.get('is_waived'), bool):
                raise ValueError('Waive status lookup returned no boolean is_waived')
            checks.append({'case': core.key(action), **check})
            known |= collect_known(core, action, analysis, executions, registry)
            known.update(core.bug_ids(check.get('bug_url')))
            associations = backend.associations(action['entity_name'])
            if associations and not core.bug_ids(associations):
                raise ValueError('Association lookup returned malformed bug records')
            known.update(core.bug_ids(associations))
        receipt('waive_checks.json', checks)
        if len(known) > 1:
            return dict(result, status='conflicting-existing-bugs', bug_ids=sorted(known))
        if saved.get('bug_status') == 'creating' and not known:
            recovered = backend.search('Description', gid)
            if len(recovered) != 1 or len(core.bug_ids(recovered)) != 1:
                return dict(result, status='creation-outcome-unknown')
            known.update(core.bug_ids(recovered))
        if known:
            bid = sorted(known)[0]
        else:
            # Preflight ALL member searches before creating one group bug.
            plans = []
            for action, analysis, executions in members:
                plan = core.process_case(action, analysis, executions, backend, registry,
                                         save, False, requester, tracking_identity=gid)
                plans.append(plan)
                if plan['status'] not in {'would-create', 'existing', 'recovered'}:
                    receipt('bug_preflight.json', plans)
                    return dict(result, status=plan['status'], case_result=plan)
                known.update(core.bug_ids(plan.get('bug_ids', [])))
            receipt('bug_preflight.json', plans)
            if len(known) > 1:
                return dict(result, status='conflicting-existing-bugs', bug_ids=sorted(known))
            if known:
                bid = sorted(known)[0]
            elif not apply:
                core.process_case(members[0][0], group_analysis, all_executions, backend,
                                  registry, save, False, requester, tracking_identity=gid,
                                  on_payload=lambda payload: receipt('group_bug_preview.json', payload))
                return dict(result, status='would-create-group-bug-and-waive-pr',
                            unwaived_cases=[m for m, c in zip(result['members'], checks) if not c['is_waived']])
            else:
                action = members[0][0]
                saved['bug_status'] = 'creating'
                save()
                bug = core.process_case(action, group_analysis, all_executions, backend,
                                        registry, save, True, requester, tracking_identity=gid,
                                        on_payload=lambda payload: receipt('group_bug_request.json', payload))
                receipt('bug_creation.json', bug)
                if bug['status'] not in {'created', 'existing', 'recovered'}:
                    return dict(result, status=bug['status'], case_result=bug)
                bid = bug['bug_ids'][0]
                result['created'] = bug.get('created', False)
        result['bug_ids'] = [bid]
        result['bug_url'] = f'https://nvbugs/{bid}'
        saved.update(bug_ids=[bid], bug_status='known')
        save()  # Durable group ID before linking all members or creating a PR.
        bug_url = f'https://nvbugs/{bid}'
        for action, _, _ in members:
            case = registry.setdefault(core.key(action), {})
            already_linked = case.get('group_id') == gid and case.get('group_linked') is True
            case.update(bug_ids=[bid], group_id=gid)
            save()
            if apply and not already_linked:
                if not requester:
                    return dict(result, status='missing-requester')
                backend.link(action['entity_name'], bid, requester)
                case['group_linked'] = True
                save()
        if not apply:
            result['link_planned'] = True
        # Refresh status after bug/link work and immediately before preview.
        items, all_waived = [], []
        for action, _, executions in members:
            check = backend.waive_check(action['entity_name'], executions[0]['stage'], action.get('platform') or '')
            if not isinstance(check.get('is_waived'), bool):
                raise ValueError('Waive recheck failed')
            if check['is_waived']:
                all_waived.append(core.key(action))
                continue
            scope = action.get('full_scope', '')
            item = {'turtle_name': action['entity_name'], 'bug_id': bid, 'bug_url': bug_url,
                    'stage_name': executions[0]['stage'], 'full_scope': scope}
            if not any((x['turtle_name'], x['full_scope']) == (item['turtle_name'], scope) for x in items):
                items.append(item)
        result['already_waived'] = all_waived
        if not items:
            return dict(result, status='already-waived')
        attempts = saved.setdefault('waive_requests', {})
        # Reuse known PR receipts; pending PR != a merged, effective waive.
        covered = {(i['turtle_name'], i.get('full_scope', ''))
                   for old in attempts.values() if old.get('pr_url')
                   for i in old['items']}
        existing_prs = sorted({a['pr_url'] for a in attempts.values() if a.get('pr_url')})
        if any(a.get('status') == 'creating' for a in attempts.values()):
            return dict(result, status='waive-pr-outcome-unknown', waive_requests=attempts)
        items = [i for i in items if (i['turtle_name'], i.get('full_scope', '')) not in covered]
        if not items:
            return dict(result, status='existing-waive-pr', pr_urls=existing_prs)
        if not requester:
            return dict(result, status='missing-requester')
        representative = members[0][2][0]
        payload = {'waive_items': items, 'target_branch': 'main', 'requester': requester,
                   'job_name': representative['job'], 'build_id': str(representative['build'])}
        # Service owns scope syntax, canonical test cleaning and waives.txt dedup.
        preview = backend.waive_preview(payload)
        receipt('waive_preview.json', {'payload': payload, 'preview': preview})
        if not isinstance(preview.get('total_new'), int) or not isinstance(preview.get('new_lines'), list):
            raise ValueError('Malformed waive preview')
        if preview['total_new'] != len(preview['new_lines']):
            raise ValueError('Inconsistent waive preview line count')
        if preview['total_new'] == 0:
            return dict(result, status='already-waived', preview=preview)
        result['waive_preview'] = preview
        if not apply:
            return dict(result, status='would-create-waive-pr', waive_payload=payload)
        batch = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
        attempt = attempts.setdefault(batch, {'items': items})
        attempt.update(status='creating', payload=payload)
        save()  # Never retry blindly after branch/commit/PR partial success.
        receipt('waive_pr_request.json', payload)
        reply = backend.waive_create(payload)
        receipt('waive_pr_response.json', reply)
        if not reply.get('pr_url'):
            raise ValueError('Waive creation returned no PR URL; reconcile original attempt')
        attempt.update(status='created', **reply)
        save()
        return dict(result, status='waive-pr-created', pr_url=reply['pr_url'],
                    pr_number=reply.get('pr_number'), lines_added=reply.get('lines_added'))
    except Exception as exc:
        # An existing bug receipt remains usable even if linking/PR work failed.
        known = set(core.bug_ids(saved.get('bug_ids', [])))
        for action, _, _ in members:
            known.update(core.bug_ids(registry.get(core.key(action), {}).get('bug_ids', [])))
        if len(known) == 1:
            saved.update(bug_ids=sorted(known), bug_status='known')
        if getattr(exc, 'data', None) is not None:
            saved['partial_response'] = exc.data
            receipt('partial_response.json', exc.data)
        save()
        result.update(bug_ids=sorted(known))
        return dict(result, status='blocked', error=str(exc))


def run_groups(core, actions, analyses, executions, backend, state_file, out, apply=False, requester=''):
    state_file, out = Path(state_file), Path(out)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    by_analysis = {core.key(a): a for a in analyses}
    by_exec = {core.key(e): e.get('executions', []) for e in executions}
    grouped, results = {}, []
    for action in actions:
        analysis = by_analysis.get(core.key(action))
        if analysis is None:
            results.append(dict(action, status='blocked', error='Missing matching analysis'))
        elif not core.eligible(action, analysis):
            results.append({'entity_name': action['entity_name'], 'platform': action.get('platform'),
                            'status': 'not-recommended-for-waive'})
        else:
            grouped.setdefault(signature(analysis), []).append((action, analysis, by_exec.get(core.key(action), [])))
    with open(str(state_file)+'.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_file.read_text()) if state_file.exists() else {'version': 1, 'cases': {}}
        save = lambda: core.atomic_json(state_file, state)
        for members in grouped.values():
            members.sort(key=lambda item: core.key(item[0]))
            result = handle_group(core, members, backend, state, save, apply, requester, out)
            results.append(result)
            # Complete group result, including early-return statuses.
            core.atomic_json(Path(out).parent/'error-groups'/result['group_id']/'result.json', result)
            core.atomic_json(out, {'results': results})
        core.atomic_json(out, {'results': results})
    return results


def log_groups(core, actions, analyses, executions, out):
    """Write failure groups locally. No backend, credentials or registry access."""
    out = Path(out)
    by_analysis = {core.key(a): a for a in analyses}
    by_exec = {core.key(e): e.get('executions', []) for e in executions}
    execution_records = {core.key(e): e for e in executions}
    grouped, results = {}, []
    for action in actions:
        analysis = by_analysis.get(core.key(action))
        # Drop stage-level entities before matching analyses or grouping errors.
        sources = (action, analysis or {}, execution_records.get(core.key(action), {}))
        if any(source.get('entity_kind') == 'stage' for source in sources):
            continue
        if analysis is None:
            results.append({'entity_name': action['entity_name'], 'platform': action.get('platform'),
                            'status': 'blocked', 'error': 'Missing matching analysis'})
            continue
        if not core.eligible(action, analysis):
            results.append({'entity_name': action['entity_name'], 'platform': action.get('platform'),
                            'status': 'not-recommended-for-waive'})
            continue
        sig = signature(analysis)
        if not sig:
            results.append({'entity_name': action['entity_name'], 'platform': action.get('platform'),
                            'status': 'blocked', 'error': 'Missing verified error signature/full error'})
            continue
        grouped.setdefault(sig, {})[core.key(action)] = {
            'entity_name': action['entity_name'], 'platform': action.get('platform'),
            'analysis': analysis, 'recommended_actions': action.get('actions', []),
            'executions': by_exec.get(core.key(action), []),
        }
    lines = ['# Failure groups — logging only', '',
             'No NVBugs lookup, creation, linking, waive preview or PR creation was performed.', '']
    for sig, members in grouped.items():
        gid = 'trtllm-error-'+hashlib.sha256(('main\n'+sig).encode()).hexdigest()[:24]
        result = {'group_id': gid, 'error_signature': sig, 'status': 'logged',
                  'members': [members[k] for k in sorted(members)],
                  'external_actions_performed': False}
        core.atomic_json(out.parent/'error-groups'/gid/'result.json', result)
        results.append(result)
        lines += [f'## {gid}', '', f'Error: {sig}', '']
        for member in result['members']:
            lines.append(f"- `{member['entity_name']}` ({member.get('platform') or 'unspecified'})")
        lines.append('')
    core.atomic_json(out, {'mode': 'logging-only', 'results': results,
                           'external_actions_performed': False})
    out.with_suffix('.md').write_text('\n'.join(lines))
    return results
