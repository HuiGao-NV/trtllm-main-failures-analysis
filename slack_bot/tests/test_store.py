import sqlite3

from slack_bot.store import Store


def test_legacy_claude_sessions_are_preserved_but_not_resumed(tmp_path):
    path = tmp_path / 'state.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE threads (thread_key TEXT PRIMARY KEY, session_id TEXT NOT NULL, skill TEXT, updated_at REAL NOT NULL)')
        conn.execute("INSERT INTO threads VALUES ('C1:1', 'old-claude-session', NULL, 0)")
    store = Store(path)
    assert store.get_session('C1:1') is None
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT session_id, backend FROM threads').fetchone() == ('old-claude-session', 'claude')
    store.set_session('C1:1', 'new-codex-session', 'example')
    assert store.get_session('C1:1') == 'new-codex-session'
    assert Store(path).get_session('C1:1') == 'new-codex-session'
