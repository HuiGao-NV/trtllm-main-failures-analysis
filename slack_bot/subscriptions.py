"""Subscriber configuration and Slack DMs for periodic main-break analysis."""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

from .monitor import atomic_json
from .round_messages import ROUND_MESSAGE_LIMIT

log = logging.getLogger("slack_bot.subscriptions")


def load_subscriber_config(path: Path) -> dict:
    if not path.exists():
        return {"users": [], "unsubscribed_users": []}
    data = json.loads(path.read_text())
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list):
        raise ValueError(f"Subscriber config must contain a users list: {path}")
    result = []
    for user in users:
        if not isinstance(user, str):
            raise ValueError("Subscribers must be email addresses or Slack user IDs")
        user = user.strip()
        if not (re.fullmatch(r"U[A-Z0-9]+", user) or re.fullmatch(r"[^\s@]+@[^\s@]+", user)):
            raise ValueError(f"Invalid subscriber: {user!r}")
        user = user.lower() if "@" in user else user
        if user not in result:
            result.append(user)
    excluded = data.get("unsubscribed_users", [])
    if not isinstance(excluded, list) or any(not isinstance(user, str) or not re.fullmatch(r"U[A-Z0-9]+", user) for user in excluded):
        raise ValueError("unsubscribed_users must contain Slack user IDs")
    return {**data, "users": result, "unsubscribed_users": list(dict.fromkeys(excluded))}


def load_subscribers(path: Path) -> list[str]:
    return load_subscriber_config(path)["users"]



class SubscriberNotifier:
    def __init__(self, settings, client, deliver):
        self.settings = settings
        self.client = client
        self.deliver = deliver
        self._subscription_lock = threading.Lock()
        self._delivery_lock = threading.Lock()
        self._sent_rounds: dict[str, set[str]] = {}

    def set_subscription(self, user_id: str, subscribe: bool) -> None:
        """Change only the triggering user's subscription, using their Slack ID."""
        if not re.fullmatch(r"U[A-Z0-9]+", user_id):
            raise ValueError("A Slack user ID is required")
        with self._subscription_lock:
            path = self.settings.main_break_subscribers_path
            config = load_subscriber_config(path)
            users = list(config["users"])
            excluded = list(config["unsubscribed_users"])
            if subscribe:
                if user_id not in users:
                    users.append(user_id)
                excluded = [user for user in excluded if user != user_id]
            else:
                kept = []
                for user in users:
                    if user == user_id:
                        continue
                    if "@" in user:
                        try:
                            if self.client.users_lookupByEmail(email=user)["user"]["id"] == user_id:
                                continue
                        except Exception:
                            log.warning("Could not resolve subscriber email %s during unsubscribe", user)
                    kept.append(user)
                users = kept
                # Also respect opt-out if an email alias cannot be resolved now
                # or is added back by an administrator later.
                if user_id not in excluded:
                    excluded.append(user_id)
            updated = {**config, "users": users, "unsubscribed_users": excluded}
            if updated != config:
                atomic_json(path, updated)

    def notify(self, event: str, cases: list[dict], *, report_path: Path | None = None,
               round_id: str = "", message_path: Path | None = None) -> None:
        # Subscribers receive only the grouped report after the round finishes.
        if event != "round_completed" or not cases:
            return
        # Reload for every event: editing subscribers.json needs no restart.
        config = load_subscriber_config(self.settings.main_break_subscribers_path)
        subscribers = config["users"]
        excluded = set(config["unsubscribed_users"])
        if not subscribers:
            return
        # Step 11 authors the payload; delivery must not regenerate, truncate,
        # escape or translate its already-valid Slack mrkdwn.
        if message_path is None:
            log.error("Missing skill message artifact for round %s; no subscriber message sent", round_id)
            return
        try:
            message = Path(message_path).read_text(encoding="utf-8")
            if not message.strip() or len(message) > ROUND_MESSAGE_LIMIT:
                raise ValueError(f"Round message must contain 1–{ROUND_MESSAGE_LIMIT} characters")
        except (OSError, ValueError):
            log.exception("Cannot read skill message for round %s", round_id)
            return
        title = "periodic-main-break-round"
        with self._delivery_lock:
            delivery_id = f"{event}:{round_id}"
            delivered = self._sent_rounds.setdefault(delivery_id, set()) if round_id else set()
            for subscriber in subscribers:
                try:
                    user = (self.client.users_lookupByEmail(email=subscriber)["user"]["id"]
                            if "@" in subscriber else subscriber)
                    if user in delivered or user in excluded:
                        continue
                    channel = self.client.conversations_open(users=user)["channel"]["id"]
                    self.deliver(channel, None, message, title=title)
                    delivered.add(user)
                    log.info("Sent %s notification to subscriber %s", event, subscriber)
                except Exception:
                    # One bad recipient must not block other subscribers or analysis.
                    log.exception("Could not send %s notification to subscriber %s", event, subscriber)
