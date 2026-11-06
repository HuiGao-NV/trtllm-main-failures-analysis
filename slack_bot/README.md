# CI-analysis Slack bot

A Slack front-end for the Claude Code skills in this repo. Mention the bot
(or DM it), it runs `claude -p` in this repository with the request, and
posts the answer back in the thread. Follow-ups in the same thread resume
the same Claude session.

Ported from `repair-bot/app.py` (`slack_bolt` Socket Mode, in-memory event
dedupe, reply-in-thread, detached launcher). Differences: `claude -p` subprocess
instead of the Agent SDK, `/skill` routing over `skills/*/SKILL.md`,
per-thread session resume, chunked mrkdwn replies, cancel, SQLite log.

```
slack_bot/
  app.py          Bolt app: handlers, worker threads, progress message, replies
  agent.py        builds and runs the `claude -p` command, cancel/timeout, JSON parse
  router.py       message -> (skill, prompt) | help | stop; skill discovery
  formatting.py   markdown -> mrkdwn, 3,900-char chunking, file-upload fallback
  store.py        SQLite: thread -> session id, request log
  config.py       env / .env / ~/.config/slack/credentials.json
  monitor.py      10-minute main-break checks and local processed-case record
  slack-bot       setup | start | stop | restart | status | logs
  tests/          pytest (no network, no Slack)
```

## Slack app setup (once)

1. https://api.slack.com/apps → create app (from scratch).
2. **Socket Mode** → enable → create an app-level token with `connections:write` (`xapp-…`).
3. **OAuth & Permissions** → Bot Token Scopes: `app_mentions:read`, `chat:write`,
   `im:history`, `im:read`, `im:write`, `users:read.email`, and `files:write`
   (optional, lets very long replies go out as a file). Install to workspace
   and copy the Bot User OAuth Token (`xoxb-…`).

   Put both tokens in the credentials file that `post_slack_message.py`
   already uses (`chmod 600`):
   ```json
   // ~/.config/slack/credentials.json
   {"bot_token": "xoxb-...", "app_token": "xapp-..."}
   ```
   Alternatively set `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` in `slack_bot/.env`
   or the environment; those override the file. `SLACK_CREDENTIALS_FILE`
   points at a different file.
4. **Event Subscriptions** → enable → bot events `app_mention`, `message.im`.
5. **Slash Commands** → create `/analyze`, `/fetch`, `/subscribe` and
   `/unsubscribe` (any description; with
   Socket Mode no Request URL is needed). Requires the `commands` scope.
6. **App Home** → enable the Messages tab ("Allow users to send Slash commands and messages from the messages tab").
7. Invite the bot to the channels where it should be mentioned or where the
   slash commands will be used (the command's anchor message is posted by the bot).

## Run

```bash
slack_bot/slack-bot setup            # .venv + requirements, copies .env.example -> .env
# tokens: ~/.config/slack/credentials.json (bot_token + app_token) or slack_bot/.env
slack_bot/slack-bot start            # background; `start --foreground` to watch
slack_bot/slack-bot status | logs | stop | restart
```

`start` first mirrors `skills/` → `.claude/skills/` and `agents/` →
`.claude/agents/` so Claude Code discovers them from the repo cwd (the
`.claude/` dir is git-ignored here).

The bot process needs `claude` on PATH and logged in (or `ANTHROPIC_*`
exported). Per-request Claude stderr goes to `slack_bot/out/claude_<thread>.log`;
the bot log is `slack_bot/out/app.log`; state is `slack_bot/.state/slack_bot.db`.

## Using it

| Message | What happens |
|---|---|
| `@bot help` | lists skills and usage |
| `@bot /trtllm-main-failures-analysis review test failures of case unittest/x.py::test_y` | runs that skill with the rest as the request (unique prefix ok: `/trtllm-main …`) |
| `@bot what's breaking on trtllm main in the last day?` | plain question; Claude Code picks a skill itself if one matches |
| reply in the thread | resumes the same Claude session (`--resume`) |
| reply `stop` | cancels the running request in that thread |
| `/fetch [days]` | runs `fetch_failures.py --days N` directly (default 7; windows snap to 1/2/7/30) and posts the triage table; JSON lands in `./<today>/` |
| `/analyze [days] [extra]` | runs the main-failures skill for the last N days (default 1, report-only); the report is posted in the thread **and DM'd to the requester** |
| `subscribe` / `/subscribe` | registers the requesting Slack user for periodic alerts and results |
| `unsubscribe` / `/unsubscribe` | removes the requesting user's notification subscription |

Slash commands post a visible anchor message (`:zap: @you ran /analyze 1`)
and use its thread for progress and the result, so follow-ups and `stop` work
the same way as for mentions. `/fetch help` or `/analyze help` prints usage.

One request per thread at a time; `SLACK_BOT_MAX_CONCURRENT` (default 2)
caps parallel Claude runs, extra requests wait and say so. A progress line is
edited every minute; the final reply is posted as mrkdwn chunks (tables are
fenced), or as a file when it is very long.

Interactive agent runs publish (Confluence / Sheets) or send Slack DMs only
when explicitly requested. The bot delivers periodic subscriber notifications
using the configuration below.

## Periodic main-break check

The service checks immediately on startup and every 10 minutes thereafter.
It queries the dashboard's current **1-day Main Break list**, including stage
groups, through `fetch_failures.py`. Configure a different dashboard lookback
with `SLACK_BOT_MAIN_BREAK_CHECK_DAYS` (supported windows: 1, 2, 7, 30).

Each iteration reads `slack_bot/.state/main_break_processed.json` (under
`SLACK_BOT_STATE_DIR` if overridden) and compares cases by
`(entity_name, platform)`. It removes records absent from the queried list,
then analyzes only new cases, one at a time. An unchanged list runs no analysis.
A case that disappears and later returns is analyzed again. On the first run,
the record is empty, so all currently listed cases are new.

Each successful case analysis is recorded immediately using an atomic file
replacement. Failed, timed-out or cancelled cases are retried on the next
check. A failed query or unreadable record does not erase the processed list.
Disappearance means absence from the configured dashboard lookback; it does
not independently prove a fix.

The latest valid query snapshot is atomically replaced at
`slack_bot/.state/main_break_current.json` (under `SLACK_BOT_STATE_DIR` if
overridden). An unchanged poll creates no new files. A failed or malformed
query preserves the previous snapshot.

Each case has a separate folder under the repository's UTC date directory.
Its name includes the case, platform and an identity hash. Retries or
reappearances get a new attempt subfolder so earlier evidence is preserved:

```text
YYYY-MM-DD/main-break-cases/<case>--<platform>--<hash>/<check-time>/
  input.json
  analysis.log
  result.json
  report.md
  ...case evidence and downloads...
```

The processed-case record includes `case_dir` and `result_file` links.
On startup, existing flat monitor inputs, logs, reports and results are moved
into this layout, with processed-case links updated.
Each new case explicitly invokes `/trtllm-main-failures-analysis` and reads
the repository's `skills/trtllm-main-failures-analysis/SKILL.md`. The bot collects
the cases queued by one poll into an analysis round. After every case in that
round has completed its attempt, the finalizer runs skill Step 8 once across
completed test-level cases to log groups of verified errors, with member cases,
evidence and recommended actions. Stage-level failures are dropped before
Step 8 grouping; their earlier analysis remains in the round report.
It does not query/create/link nvbugs or
preview/create waive PRs. After the agent prepares consolidated inputs, the
service runs the local logging command itself, without `--apply` or a registry
argument. It validates the logging-only receipt before writing the completed
report and sending the round notification:

```text
YYYY-MM-DD/main-break-rounds/<check-time>/report.md
YYYY-MM-DD/main-break-rounds/<check-time>/result.json
YYYY-MM-DD/main-break-rounds/<check-time>/failure_groups.json
YYYY-MM-DD/main-break-rounds/<check-time>/failure_groups.md
YYYY-MM-DD/main-break-rounds/<check-time>/error-groups/<group-id>/result.json
```

The combined report includes the individual analyses and their evidence links.
Confluence/Sheets publishing stays disabled. Local failure-group logs and
`tracking_report.md` live in the round directory. The existing bug/PR registry
is not accessed or changed by this logging step. Empty group dumps are also
written when a completed analysis round has no eligible cases. Round receipts
record `nvbug_creation_enabled: false` and `waive_pr_creation_enabled: false`.
The bot sends a completed-round summary to
configured subscribers. The monitor shares the Claude concurrency limit with interactive
requests and cancels its active analysis when the service shuts down. Polling
continues every 10 minutes while a separate worker analyzes new cases
serially. Queued cases that disappear are skipped; a completed analysis of a
disappeared case cannot put it back in the processed record.

Configuration (also listed in `.env.example`):

```bash
SLACK_BOT_MAIN_BREAK_CHECK_ENABLED=true
SLACK_BOT_MAIN_BREAK_CHECK_INTERVAL=600  # seconds
SLACK_BOT_MAIN_BREAK_CHECK_DAYS=1
```

Restart the service after changing code or configuration:
`slack_bot/slack-bot restart`.

## Periodic result subscribers

Edit `slack_bot/subscribers.json` to subscribe Slack users by email or member ID:

```json
{
  "users": ["huig@nvidia.com"]
}
```

The file is reloaded for each notification, so subscriber edits need no
restart. Set `users` to `[]` to disable notifications, or use
`SLACK_BOT_SUBSCRIBERS_FILE` to select another config file.

Users can DM the bot `subscribe` or `unsubscribe`, or mention it with those
commands. `/subscribe` and `/unsubscribe` slash-command handlers are also
included; register these commands in the Slack app's **Slash Commands** settings
to use Slack's slash-command interface. Commands always act on the invoking
user's Slack ID and take no target-user argument. They persist the change
atomically in the same config file and respect `SLACK_BOT_ALLOWED_USERS`.
Unsubscribing also removes matching configured email aliases. The optional
`unsubscribed_users` list records Slack ID opt-outs, so an unresolved email
alias cannot continue sending notifications; subscribing again clears the
user's opt-out.

After all case analyses and Step 8 grouping finish, the bot invokes the skill's
Step 11 to compose `slack_message_<date>.md` in the round directory. It uses the
same Slack mrkdwn format as manual skill notifications: window/counts; per-case
waive/type/reason/PRs/builds/actions/status/error; involved commits and rebase
actions when applicable; report path. The agent reads saved analysis and
evidence artifacts, rather than truncating case output to 200 characters.

The notifier sends that saved message verbatim to each subscriber, at most
3,500 characters, without Markdown conversion or a separate summary template.
If composition fails or the file is missing/invalid, the round receipt records
the failure and the notifier does not send substitute content. Unchanged polls
send no messages; shutdown during composition suppresses notification. The
message artifact and `message.log` remain with the round report for review.
Email resolution uses the existing bot's `users:read.email` scope; DMs use
`chat:write` and `im:write`. Invalid recipients or Slack errors are logged
without blocking analysis or delivery to other subscribers.

## Permissions model

Headless runs use `--permission-mode acceptEdits` plus an `--allowedTools`
allow-list (`CLAUDE_ALLOWED_TOOLS`, default: Bash Read Write Edit Glob Grep
Agent Skill ToolSearch WebFetch WebSearch). Anything outside the list is
refused rather than prompted. Set `CLAUDE_PERMISSION_MODE=bypassPermissions`
only if you need that. `SLACK_BOT_ALLOWED_USERS` restricts who may trigger runs.
Slack tokens are blanked in the child environment; `CLAUDECODE` is removed so
the nested CLI starts.

## Tests

```bash
slack_bot/.venv/bin/python -m pytest slack_bot/tests -q
```
