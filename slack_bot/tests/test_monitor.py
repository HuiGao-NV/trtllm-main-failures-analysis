import json
import threading
from pathlib import Path

import pytest

from slack_bot.agent import AgentResult
from slack_bot.config import Settings
from slack_bot.monitor import MainBreakMonitor, case_directory_name


def case(name="test_a", platform="A10", kind="test"):
    return {"entity_name": name, "platform": platform, "entity_kind": kind}


def monitor(tmp_path, monkeypatch, groups, results=None):
    settings = Settings("", "", repo_root=tmp_path, state_dir=tmp_path / ".state")
    calls = []

    def analyze(req, log_path):
        calls.append(req)
        return results.pop(0) if results else AgentResult(True, "Analysis complete.")

    m = MainBreakMonitor(settings, analyze)

    def compose(results, directory, report_path, round_id):
        path = directory / 'slack_message.md'
        path.write_text('*TRT-LLM main CI — last day*\n_Report:_ `' + str(report_path) + '`')
        return {"status": "ready", "message_path": str(path)}

    monkeypatch.setattr(m, "_compose_round_message", compose)
    monkeypatch.setattr(m, "_fetch", lambda path: {"main_broken_groups": list(groups)})
    return m, calls


def records(m):
    return json.loads(m.settings.main_break_state_path.read_text())["cases"]


def test_only_new_cases_analyzed_and_disappeared_cases_removed(tmp_path, monkeypatch):
    groups = [case(), case("test_b")]
    m, calls = monitor(tmp_path, monkeypatch, groups)
    m.run_once()
    assert len(calls) == 2
    assert {r["entity_name"] for r in records(m)} == {"test_a", "test_b"}
    for record in records(m):
        result = json.loads(Path(record["result_file"]).read_text())
        assert result["ok"] and result["analysis"] == "Analysis complete."

    # Only test_a remains: prune test_b even though there is nothing new.
    groups[:] = [case()]
    m.run_once()
    assert len(calls) == 2
    assert [r["entity_name"] for r in records(m)] == ["test_a"]

    groups.append(case("test_c"))
    m.run_once()
    assert len(calls) == 3
    assert {r["entity_name"] for r in records(m)} == {"test_a", "test_c"}

    # Reappearance after removal is a new case.
    groups.append(case("test_b"))
    m.run_once()
    assert len(calls) == 4
    groups.clear()
    m.run_once()
    assert records(m) == [] and len(calls) == 4


def test_platforms_and_stages_are_distinct_and_restart_preserves_state(tmp_path, monkeypatch):
    groups = [case(), case(platform="H100"), case("stage", None, "stage")]
    m, calls = monitor(tmp_path, monkeypatch, groups)
    m.run_once()
    assert len(calls) == 3
    restarted, new_calls = monitor(tmp_path, monkeypatch, groups)
    restarted.run_once()
    assert new_calls == []
    assert len(records(restarted)) == 3


@pytest.mark.parametrize("result", [
    AgentResult(False, "Error"),
    AgentResult(False, "Cancelled", cancelled=True),
    AgentResult(False, "Timeout", timed_out=True),
])
def test_unsuccessful_analysis_retried_without_repeating_successes(tmp_path, monkeypatch, result):
    groups = [case(), case("test_b")]
    m, calls = monitor(tmp_path, monkeypatch, groups, [AgentResult(True, "Done"), result])
    m.run_once()
    assert [r["entity_name"] for r in records(m)] == ["test_a"]
    m.run_once()
    assert len(calls) == 3 and len(records(m)) == 2


def test_failed_or_malformed_query_does_not_erase_record(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case()])
    m.run_once()
    before = m.settings.main_break_state_path.read_bytes()

    def fail(path):
        raise RuntimeError("network unavailable")

    monkeypatch.setattr(m, "_fetch", fail)
    with pytest.raises(RuntimeError):
        m.run_once()
    monkeypatch.setattr(m, "_fetch", lambda path: {"main_broken_groups": [{}]})
    with pytest.raises(KeyError):
        m.run_once()
    assert m.settings.main_break_state_path.read_bytes() == before
    assert len(calls) == 1


def test_corrupt_record_is_not_silently_replaced(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case()])
    m.settings.state_dir.mkdir()
    m.settings.main_break_state_path.write_text("invalid json")
    with pytest.raises(ValueError):
        m.run_once()
    assert m.settings.main_break_state_path.read_text() == "invalid json"
    assert not calls


def test_exception_preserves_successful_checkpoint_and_continues(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case(), case("test_b"), case("test_c")])
    count = 0

    def analyze(req, log_path):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("agent crashed")
        return AgentResult(True, "Done")

    m.analyze = analyze
    m.run_once()
    assert {r["entity_name"] for r in records(m)} == {"test_a", "test_c"}


def test_prompt_input_contains_only_one_new_case(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case(), case("test_b")])
    m.run_once()
    inputs = [json.loads(p.read_text()) for p in tmp_path.glob("*/main-break-cases/*/*/input.json")]
    assert len(inputs) == 2
    assert all(len(p["main_broken_groups"]) == 1 for p in inputs)
    assert all("Analyze ONLY the one case/platform" in req.prompt for req in calls)
    assert all(req.resume_session_id is None for req in calls)


def test_scheduler_runs_immediately_repeats_and_stop_cancels(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [])
    m.settings.main_break_check_interval = 0.01
    twice = threading.Event()
    count = 0

    def iteration(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            twice.set()
            m.stop()

    monkeypatch.setattr(m, "run_once", iteration)
    m.start()
    assert twice.wait(2)
    m._thread.join(2)
    assert not m._thread.is_alive() and count == 2


def test_stop_during_analysis_does_not_mark_case_processed(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case(), case("test_b")])

    def analyze(req, log_path):
        m.stop()
        assert req.cancel.is_set()
        return AgentResult(True, "Stopped")

    m.analyze = analyze
    m.run_once()
    assert records(m) == []


def test_disabled_monitor_does_not_start(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [])
    m.settings.main_break_check_enabled = False
    m.start()
    assert m._thread is None


def test_polling_continues_during_analysis_and_removed_case_not_restored(tmp_path, monkeypatch):
    groups = [case()]
    m, _ = monitor(tmp_path, monkeypatch, groups)
    m.settings.main_break_check_interval = 0.01
    started, release, polled_empty = threading.Event(), threading.Event(), threading.Event()

    def fetch(path):
        if not groups:
            polled_empty.set()
        return {"main_broken_groups": list(groups)}

    def analyze(req, log_path):
        started.set()
        assert release.wait(2)
        return AgentResult(True, "Done")

    monkeypatch.setattr(m, "_fetch", fetch)
    m.analyze = analyze
    try:
        m.start()
        assert started.wait(2)
        groups.clear()
        assert polled_empty.wait(2)
        # Synchronize with the completed reconciliation, not just the query.
        m.run_once(background=True)
        release.set()
        m._queue.join()
        assert records(m) == []
    finally:
        release.set()
        m.stop()
        m._thread.join(2)
        m._worker.join(2)


def test_queued_cases_removed_or_reappearing_get_correct_generation(tmp_path, monkeypatch):
    groups = [case(), case("test_b")]
    m, calls = monitor(tmp_path, monkeypatch, groups)
    m.run_once(background=True)
    assert m._queue.qsize() == 2
    groups.clear()
    m.run_once(background=True)
    groups.append(case())
    m.run_once(background=True)
    # The two stale tasks must be skipped, including the old occurrence of A.
    while not m._queue.empty():
        task = m._queue.get_nowait()
        m._execute(task)
        m._queue.task_done()
    assert len(calls) == 1
    assert [r["entity_name"] for r in records(m)] == ["test_a"]


def test_inflight_case_is_not_enqueued_again_on_unchanged_poll(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case()])
    m.run_once(background=True)
    m.run_once(background=True)
    assert m._queue.qsize() == 1


def test_query_uses_script_and_rejects_missing_metadata(tmp_path, monkeypatch):
    import subprocess
    from slack_bot import monitor as mod

    settings = Settings("", "", repo_root=tmp_path)
    m = MainBreakMonitor(settings, None)
    output = tmp_path / "snapshot.json"

    def run(cmd, **kwargs):
        assert cmd[1].endswith("scripts/fetch_failures.py")
        assert "--include-stages" in cmd
        assert cmd[cmd.index("--days") + 1] == "1"
        Path(cmd[cmd.index("--out") + 1]).write_text(json.dumps({"main_broken_groups": []}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", run)
    with pytest.raises(ValueError, match="snapshot metadata"):
        m._fetch(output)


def test_snapshot_is_replaced_in_place_without_new_files_on_unchanged_poll(tmp_path, monkeypatch):
    groups = [case()]
    m, calls = monitor(tmp_path, monkeypatch, groups)
    m.run_once()
    before = set(tmp_path.rglob("*"))
    m.run_once()
    assert set(tmp_path.rglob("*")) == before
    assert len(calls) == 1
    groups.clear()
    m.run_once()
    snapshot = json.loads(m.settings.main_break_snapshot_path.read_text())
    assert snapshot["main_broken_groups"] == []
    assert set(tmp_path.rglob("*")) == before


def test_case_files_are_grouped_and_prompt_keeps_evidence_in_case_directory(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case(), case(platform="H100")])
    m.run_once()
    dirs = []
    for record in records(m):
        directory = Path(record["case_dir"])
        dirs.append(directory)
        assert directory.parent.parent.name == "main-break-cases"
        assert (directory / "input.json").exists()
        assert (directory / "result.json").exists()
        assert record["result_file"] == str(directory / "result.json")
        req = next(req for req in calls if str(directory / "input.json") in req.prompt)
        assert f"RUN_DIR={directory}" in req.prompt
        assert str(directory / "report.md") in req.prompt
    assert dirs[0].parent != dirs[1].parent


def test_case_directory_names_cannot_escape_or_collide_after_sanitizing():
    keys = [("../../test/a", None), ("..::test::a", None), ("../../test/a", ""), ("../../test/a", "H100")]
    names = [case_directory_name(key) for key in keys]
    assert len(set(names)) == len(keys)
    assert all('/' not in name and len(name) < 200 for name in names)
    assert len(case_directory_name(('x' * 1000, 'platform' * 100))) < 200


def test_invalid_fetch_preserves_previous_snapshot(tmp_path, monkeypatch):
    import subprocess
    from slack_bot import monitor as mod

    m, _ = monitor(tmp_path, monkeypatch, [case()])
    m.run_once()
    before = m.settings.main_break_snapshot_path.read_bytes()
    monkeypatch.setattr(m, "_fetch", MainBreakMonitor._fetch.__get__(m))

    def run(cmd, **kwargs):
        Path(cmd[cmd.index("--out") + 1]).write_text('{"main_broken_groups": []}')
        return subprocess.CompletedProcess(cmd, 0, '', '')

    monkeypatch.setattr(mod.subprocess, 'run', run)
    with pytest.raises(ValueError):
        m.run_once()
    assert m.settings.main_break_snapshot_path.read_bytes() == before
    assert not list(m.settings.state_dir.glob('main-break-fetch-*'))


def test_existing_monitor_files_are_organized_and_record_links_updated(tmp_path, monkeypatch):
    from slack_bot.monitor import atomic_json

    m, _ = monitor(tmp_path, monkeypatch, [])
    run_dir = tmp_path / '2026-10-28'
    run_dir.mkdir()
    stem = 'main-break-030603_000971-0'
    atomic_json(run_dir / f'{stem}.json', {'main_broken_groups': [case()]})
    (run_dir / f'{stem}.log').write_text('log')
    (run_dir / f'{stem}-report.md').write_text('report')
    atomic_json(run_dir / f'{stem}-result.json', {
        'ok': True, 'analysis': 'done; report: ' + str(run_dir / f'{stem}-report.md'),
    })
    m._save_processed({('test_a', 'A10'): {
        **case(), 'result_file': str(run_dir / f'{stem}-result.json'),
    }})
    # Unrelated evidence and old snapshots are not treated as case inputs.
    (run_dir / 'full_error_shared.json').write_text('{}')
    (run_dir / 'main-break-current-030603_000971.json').write_text('{}')
    m._organize_legacy_files()
    record = records(m)[0]
    directory = Path(record['case_dir'])
    assert {p.name for p in directory.iterdir()} == {'input.json', 'analysis.log', 'result.json', 'report.md'}
    assert Path(record['result_file']).read_text().find('done') >= 0
    assert str(directory / 'report.md') in json.loads(Path(record['result_file']).read_text())['analysis']
    assert not (run_dir / f'{stem}.json').exists()
    assert (run_dir / 'full_error_shared.json').exists()
    m._organize_legacy_files()  # Idempotent on subsequent starts.
    assert records(m)[0] == record


def test_only_completed_round_notifies_after_all_case_results_are_saved(tmp_path, monkeypatch):
    groups = [case(), case('test_b')]
    m, calls = monitor(tmp_path, monkeypatch, groups)
    events = []

    def notify(event, cases, **kwargs):
        events.append((event, cases))
        assert event == 'round_completed'
        assert kwargs['report_path'].exists()
        assert len(cases) == 2 and len(calls) == 2
        assert len(records(m)) == 2
        assert all(Path(case['result_file']).exists() for case in cases)

    m.notify = notify
    m.run_once()
    assert [event for event, _ in events] == ['round_completed']
    assert all(req.skill == 'trtllm-main-failures-analysis' for req in calls)
    assert all('Read and follow the trtllm-main-failures-analysis skill' in req.prompt for req in calls)
    m.run_once()
    assert len(events) == 1


def test_notification_failure_does_not_repeat_processed_analysis(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case()])

    def fail(*args, **kwargs):
        raise RuntimeError('Slack unavailable')

    m.notify = fail
    m.run_once()
    assert len(records(m)) == 1
    m.run_once()
    assert len(calls) == 1


def test_failed_case_retry_only_notifies_after_each_analysis_round(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case()], [AgentResult(False, 'Failed')])
    events = []
    m.notify = lambda event, cases, **kwargs: events.append(event)
    m.run_once()
    m.run_once()
    assert events == ['round_completed', 'round_completed']


def test_queued_rounds_finish_independently_without_early_notifications(tmp_path, monkeypatch):
    groups = [case(), case('test_b')]
    m, calls = monitor(tmp_path, monkeypatch, groups)
    events = []
    m.notify = lambda event, cases, **kwargs: events.append((event, cases))
    m.run_once(background=True)
    groups.append(case('test_c'))
    m.run_once(background=True)
    assert not events
    m._execute(m._queue.get_nowait())
    assert not events and len(calls) == 1
    m._execute(m._queue.get_nowait())
    assert len(events) == 1 and len(events[0][1]) == 2
    m._execute(m._queue.get_nowait())
    assert len(events) == 2 and len(events[1][1]) == 1
    assert {case['entity_name'] for case in events[0][1]} == {'test_a', 'test_b'}


def test_round_summary_includes_failures_timeouts_and_skipped_cases(tmp_path, monkeypatch):
    groups = [case(), case('test_b'), case('test_c'), case('test_d')]
    m, calls = monitor(tmp_path, monkeypatch, groups, [
        AgentResult(True, 'good'), AgentResult(False, 'failed'),
        AgentResult(False, 'timed out', timed_out=True),
    ])
    events = []
    m.notify = lambda event, cases, **kwargs: events.append((cases, kwargs))
    m.run_once(background=True)
    groups.pop()  # The last queued case disappears before analysis.
    m.run_once(background=True)
    while not m._queue.empty():
        m._execute(m._queue.get_nowait())
    assert len(events) == 1
    cases, kwargs = events[0]
    assert {c['status'] for c in cases} == {'completed', 'failed', 'timed_out', 'skipped'}
    report = kwargs['report_path']
    assert 'failed' in report.read_text() and 'timed out' in report.read_text()
    assert len(records(m)) == 1


def test_shutdown_during_round_suppresses_round_notification(tmp_path, monkeypatch):
    m, calls = monitor(tmp_path, monkeypatch, [case()])
    events = []
    m.notify = lambda *args, **kwargs: events.append(args)

    def analyze(req, log_path):
        m.stop()
        return AgentResult(False, 'cancelled', cancelled=True)

    m.analyze = analyze
    m.run_once()
    assert events == []


def test_group_tracking_runs_once_after_case_analyses_before_notification(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case(), case('test_b')])
    order = []

    def analyze(req, log_path):
        if log_path.name == 'tracking.log':
            order.append('tracking')
            index = json.loads((log_path.parent / 'tracking_inputs.json').read_text())
            assert len(index['cases']) == 2
            assert len(index['action_files']) == 2
            assert 'Execute ONLY Step 8' in req.prompt
            actions = [{"entity_name": c["entity_name"], "platform": c["platform"],
                        "handler": "flaky", "actions": [{"action": "propose-waive"}]}
                       for c in index["cases"]]
            analyses = [{"entity_name": c["entity_name"], "platform": c["platform"],
                         "error_signature": "same verified native crash", "full_error": "stderr",
                         "reasoning": "verified", "evidence_files": []} for c in index["cases"]]
            for name, data in [("actions", actions), ("analyses", analyses), ("executions", [])]:
                (log_path.parent / f"{name}_for_groups.json").write_text(json.dumps({"results": data}))
            return AgentResult(True, 'Failure groups logged locally.')
        order.append('analysis')
        assert 'Defer Step 8' in req.prompt
        directory = log_path.parent
        (directory / 'actions_case.json').write_text(json.dumps({
            'entity_name': directory.name, 'actions': [{'action': 'propose-waive'}]}))
        return AgentResult(True, 'Case analyzed.')

    m.analyze = analyze
    m.notify = lambda *args, **kwargs: order.append('notification')
    m.run_once()
    assert order == ['analysis', 'analysis', 'tracking', 'notification']
    result_path = next(tmp_path.glob('20*/main-break-rounds/*/result.json'))
    result = json.loads(result_path.read_text())
    assert result['tracking']['status'] == 'completed'
    assert result['tracking']['group_count'] == 1
    assert result['tracking']['nvbug_creation_enabled'] is False
    assert result['tracking']['waive_pr_creation_enabled'] is False
    groups = json.loads(Path(result['tracking']['groups_file']).read_text())
    assert groups['mode'] == 'logging-only' and len(groups['results'][0]['members']) == 2
    assert 'Failure groups logged locally.' in result_path.with_name('report.md').read_text()


def test_tracking_failure_recorded_without_duplicate_case_analysis(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case()])
    calls = []

    def analyze(req, log_path):
        calls.append(log_path.name)
        if log_path.name == 'tracking.log':
            raise RuntimeError('worker unavailable')
        (log_path.parent / 'actions_case.json').write_text(json.dumps({
            'actions': [{'action': 'propose-waive'}]}))
        return AgentResult(True, 'Analyzed.')

    m.analyze = analyze
    m.run_once()
    result = json.loads(next(tmp_path.glob('20*/main-break-rounds/*/result.json')).read_text())
    assert result['tracking']['status'] == 'failed'
    m.run_once()
    assert calls == ['analysis.log', 'tracking.log']


def test_round_dumps_empty_groups_without_creating_or_touching_registry(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case()])
    registry = m.settings.state_dir / 'waive_bug_registry.json'
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text('preserve-existing-receipts')
    events = []

    def notify(event, cases, **kwargs):
        output = kwargs['report_path'].with_name('failure_groups.json')
        assert output.exists()
        payload = json.loads(output.read_text())
        assert payload['mode'] == 'logging-only' and payload['results'] == []
        assert payload['external_actions_performed'] is False
        events.append(event)

    m.notify = notify
    m.run_once()
    assert events == ['round_completed']
    assert registry.read_text() == 'preserve-existing-receipts'
    receipt = json.loads(next(tmp_path.glob('20*/main-break-rounds/*/result.json')).read_text())
    assert receipt['tracking']['group_count'] == 0
    assert receipt['tracking']['nvbug_creation_enabled'] is False
    assert receipt['tracking']['waive_pr_creation_enabled'] is False


def test_stage_failures_are_analyzed_but_excluded_before_step8(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case('B300-PyTorch-1', None, 'stage')])
    calls = []

    def analyze(req, log_path):
        calls.append(log_path.name)
        (log_path.parent / 'actions_case.json').write_text(json.dumps({
            'entity_name': 'B300-PyTorch-1', 'actions': [{'action': 'propose-waive'}]}))
        return AgentResult(True, 'Stage analysis complete.')

    m.analyze = analyze
    m.run_once()
    assert calls == ['analysis.log']  # No Step8 agent for a stage-only round.
    receipt = json.loads(next(tmp_path.glob('20*/main-break-rounds/*/result.json')).read_text())
    assert receipt['results'][0]['entity_kind'] == 'stage'
    assert receipt['tracking']['group_count'] == 0
    assert json.loads(Path(receipt['tracking']['groups_file']).read_text())['results'] == []


def test_step11_composes_message_after_report_and_before_delivery(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case()])
    # Exercise the real composition pass rather than the fixture's stub.
    monkeypatch.setattr(m, '_compose_round_message',
                        MainBreakMonitor._compose_round_message.__get__(m))
    order = []
    expected = '*TRT-LLM main CI — last day*\n• *Reason:* complete verified mechanism'

    def analyze(req, log_path):
        if log_path.name == 'message.log':
            order.append('compose')
            assert (log_path.parent / 'report.md').exists()
            assert (log_path.parent / 'failure_groups.json').exists()
            assert 'Step 11 message composition' in req.prompt
            date = log_path.parent.parent.parent.name
            (log_path.parent / f'slack_message_{date}.md').write_text(expected)
            return AgentResult(True, 'Saved message.')
        order.append('case')
        return AgentResult(True, 'Analysis complete.')

    def notify(event, cases, **kwargs):
        order.append('notify')
        assert kwargs['message_path'].read_text() == expected

    m.analyze = analyze
    m.notify = notify
    m.run_once()
    assert order == ['case', 'compose', 'notify']
    receipt = json.loads(next(tmp_path.glob('20*/main-break-rounds/*/result.json')).read_text())
    assert receipt['message']['status'] == 'ready'


def test_missing_step11_message_prevents_template_notification(tmp_path, monkeypatch):
    m, _ = monitor(tmp_path, monkeypatch, [case()])
    monkeypatch.setattr(m, '_compose_round_message',
                        MainBreakMonitor._compose_round_message.__get__(m))
    m.analyze = lambda req, log_path: AgentResult(True, 'No message file was written.')
    events = []
    m.notify = lambda *args, **kwargs: events.append(args)
    m.run_once()
    assert events == []
    receipt = json.loads(next(tmp_path.glob('20*/main-break-rounds/*/result.json')).read_text())
    assert receipt['message']['status'] == 'failed'
