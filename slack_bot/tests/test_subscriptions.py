import json
from pathlib import Path

import pytest

from slack_bot.config import Settings
from slack_bot.subscriptions import SubscriberNotifier, load_subscribers


class Client:
    def __init__(self):
        self.lookups = []
        self.opened = []

    def users_lookupByEmail(self, email):
        self.lookups.append(email)
        if email == 'bad@nvidia.com':
            raise RuntimeError('users_not_found')
        return {'user': {'id': 'U1' if email == 'huig@nvidia.com' else 'U2'}}

    def conversations_open(self, users):
        self.opened.append(users)
        return {'channel': {'id': 'D' + users}}


def message_file(tmp_path, text=None):
    path = tmp_path / 'slack_message.md'
    if text is None:
        text = ('*TRT-LLM main CI — last day*\n'
                '*1. `test_a`* (A10)\n'
                '• *Waived:* N\n• *Type:* Unresolved\n'
                '• *Reason:* Root cause and next action.\n'
                '• *PRs / builds:* #123(456)\n• *Action:* request-owner-triage\n'
                '• *Status:* open\n• *Error:*\n```verified error```\n'
                f'_Report:_ `{tmp_path / "report.md"}`')
    path.write_text(text)
    return path


def outcomes(analysis='Root cause and next action.', status='completed'):
    return [{'entity_name': 'test_a', 'platform': 'A10', 'status': status, 'analysis': analysis}]


def test_load_normalizes_and_deduplicates_subscribers(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': [' HUIG@nvidia.com ', 'huig@nvidia.com', 'U1']}))
    assert load_subscribers(path) == ['huig@nvidia.com', 'U1']
    assert load_subscribers(tmp_path / 'missing.json') == []


@pytest.mark.parametrize('data', [{}, {'users': 'huig@nvidia.com'}, {'users': [42]}, {'users': ['C123']}, {'users': ['not a user']}])
def test_invalid_config_is_rejected(tmp_path, data):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_subscribers(path)


def test_notifications_reload_config_and_failed_recipient_does_not_block_others(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['bad@nvidia.com', 'huig@nvidia.com', 'U1']}))
    settings = Settings('', '', subscribers_file=path)
    client = Client()
    sent = []
    notifier = SubscriberNotifier(settings, client, lambda *args, **kwargs: sent.append((args, kwargs)))
    cases = outcomes()
    notifier.notify('round_completed', cases, message_path=message_file(tmp_path))
    assert len(sent) == 1  # Email + ID resolve to the same subscriber.
    assert sent[0][0][0] == 'DU1'
    assert 'TRT-LLM main CI' in sent[0][0][2]
    path.write_text(json.dumps({'users': ['U2']}))
    (tmp_path / 'report.md').write_text('report')
    notifier.notify('round_completed', cases, report_path=tmp_path / 'report.md', message_path=message_file(tmp_path))
    assert len(sent) == 2 and sent[1][0][0] == 'DU2'
    assert 'Root cause and next action.' in sent[1][0][2]
    assert str(tmp_path / 'report.md') in sent[1][0][2]
    path.write_text(json.dumps({'users': []}))
    notifier.notify('round_completed', cases, message_path=message_file(tmp_path))
    assert len(sent) == 2


def test_failed_dm_does_not_block_another_subscriber(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['U1', 'U2']}))
    sent = []

    def deliver(channel, thread, text, **kwargs):
        if channel == 'DU1':
            raise RuntimeError('cannot_dm_user')
        sent.append(channel)

    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(), deliver)
    notifier.notify('round_completed', outcomes('Analysis failed; will retry', 'failed'), message_path=message_file(tmp_path))
    assert sent == ['DU2']


def test_default_subscriber_config_is_valid():
    path = Path(__file__).resolve().parents[1] / 'subscribers.json'
    assert isinstance(load_subscribers(path), list)


def test_subscribe_unsubscribe_updates_only_requesting_user_and_is_idempotent(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['huig@nvidia.com', 'U2']}))
    client = Client()
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), client,
                                  lambda *args, **kwargs: sent.append(args[0]))
    notifier.set_subscription('U1', False)
    data = json.loads(path.read_text())
    assert data['users'] == ['U2'] and data['unsubscribed_users'] == ['U1']
    notifier.set_subscription('U1', False)
    assert json.loads(path.read_text()) == data
    notifier.set_subscription('U1', True)
    notifier.set_subscription('U1', True)
    data = json.loads(path.read_text())
    assert data['users'] == ['U2', 'U1'] and data['unsubscribed_users'] == []
    notifier.notify('round_completed', outcomes(), message_path=message_file(tmp_path))
    assert sent == ['DU2', 'DU1']


def test_unsubscribe_blocks_unresolved_email_alias_until_resubscribed(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['huig@nvidia.com']}))
    client = Client()
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), client,
                                  lambda *args, **kwargs: sent.append(args[0]))
    lookup = client.users_lookupByEmail
    client.users_lookupByEmail = lambda **kwargs: (_ for _ in ()).throw(RuntimeError('Slack unavailable'))
    notifier.set_subscription('U1', False)
    client.users_lookupByEmail = lookup
    notifier.notify('round_completed', outcomes(), message_path=message_file(tmp_path))
    assert sent == []
    notifier.set_subscription('U1', True)
    notifier.notify('round_completed', outcomes(), message_path=message_file(tmp_path))
    assert sent == ['DU1']


def test_concurrent_self_subscriptions_preserve_other_users(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / 'subscribers.json'
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(), None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: notifier.set_subscription(f'U{i}', True), range(8)))
    assert set(load_subscribers(path)) == {f'U{i}' for i in range(8)}


def test_discovery_and_individual_analysis_events_never_notify(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['U1']}))
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(),
                                  lambda *args, **kwargs: sent.append(args))
    notifier.notify('discovered', outcomes())
    notifier.notify('analyzed', outcomes())
    assert sent == []


def test_periodic_check_events_are_ignored_even_with_message_and_cases(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['U1', 'huig@nvidia.com']}))
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(),
                                  lambda *args, **kwargs: sent.append(args))
    artifact = message_file(tmp_path, '*Periodic check*\nCurrent cases: 0\n')
    notifier.notify('periodic_check', [], message_path=artifact, round_id='check1')
    notifier.notify('periodic_check', [], message_path=artifact, round_id='check1')
    notifier.notify('periodic_check', outcomes(), message_path=artifact, round_id='check2')
    assert sent == []


def test_round_notification_sends_saved_skill_message_verbatim(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['U1']}))
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(),
                                  lambda *args, **kwargs: sent.append(args))
    message = ('*TRT-LLM main CI — last day*\n'
               '*1. `test_a`* (A10)\n• *Reason:* ' + 'Detailed root cause. ' * 20 +
               '\n• *PRs / builds:* #123(456, 457)\n'
               '• *Action:* file-nvbug; propose-waive test_a\n'
               '• *Error:*\n```x &lt; y &amp; z```\n'
               '*Commits involved:*\n• culprit: `abcd1234` #123 @author\n'
               f'_Report:_ `{tmp_path / "report.md"}`\n')
    artifact = message_file(tmp_path, message)
    notifier.notify('round_completed', outcomes(), message_path=artifact,
                    report_path=tmp_path / 'report.md', round_id='round1')
    assert len(sent) == 1
    assert sent[0][2] == message  # No conversion, truncation or replacement summary.


def test_all_error_groups_sent_once_for_round_even_with_repeated_callback(tmp_path):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['huig@nvidia.com', 'U1']}))
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(),
                                  lambda *args, **kwargs: sent.append(args))
    message = '*Round*\n*G1. Shared CUDA error*\nCases: test_a, test_b\n*G2. Assertion*\nCase: test_c'
    artifact = message_file(tmp_path, message)
    cases = outcomes() + [{'entity_name': 'test_b'}, {'entity_name': 'test_c'}]
    for _ in range(2):
        notifier.notify('round_completed', cases, message_path=artifact, round_id='round1')
    assert len(sent) == 1 and sent[0][2] == message


@pytest.mark.parametrize('content', [None, '', 'x' * 3501])
def test_missing_or_invalid_skill_message_is_not_replaced_with_template(tmp_path, content):
    path = tmp_path / 'subscribers.json'
    path.write_text(json.dumps({'users': ['U1']}))
    sent = []
    notifier = SubscriberNotifier(Settings('', '', subscribers_file=path), Client(),
                                  lambda *args, **kwargs: sent.append(args))
    artifact = tmp_path / 'message.md'
    if content is not None:
        artifact.write_text(content)
    notifier.notify('round_completed', outcomes(), message_path=artifact)
    assert sent == []
