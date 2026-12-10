import json

import pytest

from slack_bot.round_messages import notification_groups, problem_summary_lines, validate_round_message


def case(tmp_path, name, platform, signature=None, status="completed", **extra):
    directory = tmp_path / (name + "-" + str(platform))
    directory.mkdir(exist_ok=True)
    if signature is not None:
        (directory / "analysis_case.json").write_text(json.dumps({
            "entity_name": name, "platform": platform, "error_signature": signature,
        }))
    return {"entity_name": name, "platform": platform, "status": status,
            "case_dir": str(directory), **extra}


def test_same_error_groups_all_cases_across_tests_and_platforms(tmp_path):
    results = [case(tmp_path, "test_a", "A10", "CUDA error at 0xabc\n access failed"),
               case(tmp_path, "test_b", "H100", "CUDA error at 0xdef access   failed"),
               case(tmp_path, "test_c", "A10", "AssertionError: shapes differ")]
    grouped = notification_groups(results, tmp_path)
    assert grouped["case_count"] == 3 and grouped["group_count"] == 2
    assert [member["entity_name"] for member in grouped["groups"][0]["members"]] == ["test_a", "test_b"]
    assert grouped["groups"][0]["error_signature"] == "CUDA error at <address> access failed"
    assert grouped["groups"][1]["members"][0]["entity_name"] == "test_c"


def test_missing_conflicting_and_failed_evidence_is_not_merged(tmp_path):
    results = [case(tmp_path, "unknown_a", "A10"), case(tmp_path, "unknown_b", "A10"),
               case(tmp_path, "failed", "A10", "same error", status="failed"),
               case(tmp_path, "conflict", "A10", "first error")]
    directory = tmp_path / "conflict-A10"
    (directory / "analysis_other.json").write_text(json.dumps({"error_signature": "different error"}))
    grouped = notification_groups(results, tmp_path)
    assert grouped["group_count"] == 4
    assert all(not group["verified"] for group in grouped["groups"])
    assert grouped["groups"][2]["members"][0]["status"] == "failed"


def test_full_error_fallback_and_stage_cases_are_included(tmp_path):
    results = [case(tmp_path, "test", "A10", full_error="Network timeout"),
               case(tmp_path, "stage", None, full_error="Network timeout", entity_kind="stage")]
    grouped = notification_groups(results, tmp_path)
    assert grouped["group_count"] == 1
    assert len(grouped["groups"][0]["members"]) == 2


def test_round_consolidated_evidence_matches_exact_case_identity(tmp_path):
    results = [case(tmp_path, "same_test", "A10"), case(tmp_path, "same_test", "H100")]
    (tmp_path / "analyses_for_groups.json").write_text(json.dumps({"results": [
        {"entity_name": "same_test", "platform": "A10", "error_signature": "one"},
        {"entity_name": "same_test", "platform": "H100", "error_signature": "two"},
    ]}))
    grouped = notification_groups(results, tmp_path)
    assert [group["error_signature"] for group in grouped["groups"]] == ["one", "two"]


@pytest.mark.parametrize("message", ["", "x" * 3501, "*G1. Error*", "*G1. Error*\n*G1. Duplicate*\n*G2. Other*", "*G1. Error*\n*G2. Other*\n*G3. Invented*"])
def test_validation_rejects_missing_duplicate_or_extra_group_blocks(message):
    groups = {"groups": [{"group_id": "G1"}, {"group_id": "G2"}]}
    with pytest.raises(ValueError):
        validate_round_message(message, groups)


def test_validation_accepts_one_consolidated_message_covering_all_groups():
    validate_round_message("*Round*\n*G1. Error*\n2 cases\n*G2. Other*\n1 case\n_Report:_ path",
                           {"groups": [{"group_id": "G1"}, {"group_id": "G2"}]})


def test_case_preview_shows_real_names_and_bounds_long_parameter_lists(tmp_path):
    results = [case(tmp_path, 'test_' + 'a' * 210, 'CPU', 'same'),
               case(tmp_path, 'test_' + 'b' * 210, 'CPU', 'same')]
    grouped = notification_groups(results, tmp_path)
    preview = grouped['groups'][0]['case_names_preview']
    assert preview.startswith('test_') and preview.endswith('…')
    assert len(preview) == 400
    validate_round_message('*G1. Error*\n• *Cases:* ' + preview, grouped)
    with pytest.raises(ValueError, match='case-name preview'):
        validate_round_message('*G1. Error*\n2 cases', grouped)
    with pytest.raises(ValueError, match='case-name preview'):
        validate_round_message('*G1. Error*\n• *Cases:* invented_case', grouped)


def test_case_preview_preserves_method_names_and_escapes_slack():
    from slack_bot.round_messages import case_names_preview
    preview = case_names_preview([{'entity_name': 'unittest/path/test_example.py::test_one[x<2/a]'},
                                  {'entity_name': 'unittest/path/test_example.py::test_two'}])
    assert preview == 'test_example.py::test_one[x&lt;2/a]; test_example.py::test_two'


def test_summary_resolves_conflict_and_fix_prs_from_commit_evidence(tmp_path):
    result = case(tmp_path, 'test_contracts[param]', 'CPU', 'forbidden import')
    directory = tmp_path / 'test_contracts[param]-CPU'
    (directory / 'analysis_case.json').write_text(json.dumps({
        'entity_name': result['entity_name'], 'platform': 'CPU',
        'error_signature': 'forbidden import', 'early_commit': 'aaa',
        'late_commit': 'bbb', 'fix_commit': 'ccc', 'mr': '999',
        'reasoning': 'The new checker rejects the other PRs frontend import.'}))
    (directory / 'problem_commits.json').write_text(json.dumps({'commits': [
        {'role': 'early', 'sha': 'aaa', 'pr': 10},
        {'role': 'late', 'sha': 'bbb', 'pr': 20},
        {'role': 'fix', 'sha': 'ccc', 'pr': 30, 'pr_merged': '2026-12-01T00:00:00Z'},
        {'role': 'culprit', 'sha': 'unrelated', 'pr': 99},
    ]}))
    table = '\n'.join(problem_summary_lines(notification_groups([result], tmp_path)))
    assert 'test_contracts[param]' in table and 'CPU' in table
    assert '[#10]' in table and '[#20]' in table and '[#30]' in table
    assert 'merged; executed recovery checked separately' in table
    assert '[#999]' not in table and '[#99]' not in table
    assert 'checker rejects' in table


@pytest.mark.parametrize('missing', ['Introducing PRs', 'Fix PR', 'Reason'])
def test_subscriber_message_rejects_missing_required_summary_field(missing):
    fields = {'Introducing PRs': 'Not attributed (infrastructure)',
              'Fix PR': 'Not identified', 'Reason': 'Setup dependency download failed.'}
    message = '*G1. Setup failure*\n' + '\n'.join(
        f'• *{key}:* {value}' for key, value in fields.items() if key != missing)
    with pytest.raises(ValueError, match=missing):
        validate_round_message(message, {'groups': [{'group_id': 'G1'}]}, require_summary_fields=True)


def test_subscriber_summary_accepts_explicit_unidentified_prs():
    message = ('*G1. Setup*\n• *Introducing PRs:* Not attributed (infrastructure)\n'
               '• *Fix PR:* Not identified\n• *Reason:* Dependency setup failed.')
    validate_round_message(message, {'groups': [{'group_id': 'G1'}]}, require_summary_fields=True)
