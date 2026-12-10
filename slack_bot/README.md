# CI-analysis Slack bot

A Slack front-end for the Codex skills in this repo. Mention the bot
(or DM it), it runs `codex exec --json` in this repository with the request, and
posts the answer back in the thread. Follow-ups in the same thread resume
the same Codex session.

Ported from `repair-bot/app.py` (`slack_bolt` Socket Mode, in-memory event
dedupe, reply-in-thread, detached launcher). Differences: `codex exec --json` subprocess
instead of the Agent SDK, `/skill` routing over `codex_skills/*/SKILL.md`,
per-thread session resume, chunked mrkdwn replies, cancel, SQLite log.

```
slack_bot/
  app.py          Bolt app: handlers, worker threads, progress message, replies
  agent.py        runs Codex, parses JSONL events, resumes threads, cancel/timeout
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

`start` copies `codex_skills/` into `.agents/skills/` so Codex discovers
repo-local skills. `CI_ANALYSIS_SKILLS_DIR` selects another Codex-format source;
the launcher uses the same `.env` configuration as the service. Codex playbooks
under each skill's `references/agents/` replace the Claude-specific subagents.

Install Codex CLI and authenticate **as the account running the service**:

```bash
codex login
codex login status
```

The bot finds `codex` on PATH or at `~/.local/bin/codex`. Set `CODEX_BIN` for
another executable. `CODEX_MODEL` optionally overrides the CLI's configured
model; otherwise the existing CLI model/provider configuration is preserved.
`CODEX_HOME` can select another configuration/auth directory. API-key users
can provide `CODEX_API_KEY` to the service instead of saved CLI login.
Install/authenticate `gh` for GitHub investigation, and provide network access
to Slack, the configured model endpoint, GitHub, and NVIDIA's internal CI APIs.

Per-request Codex stderr goes to `<output_dir>/<UTC-date>/codex_<thread>.log`;
the launcher log is `slack_bot/out/app.log`; state defaults to
`slack_bot/.state/slack_bot.db`. Codex token usage is not converted into a
fabricated dollar cost. Old Claude thread records remain in SQLite but are
not resumed; the first follow-up creates a new Codex session.

Set `CI_ANALYSIS_OUTPUT_DIR=/path/to/analysis-results` in `slack_bot/.env`
or the service environment to save all fetched data, analysis evidence,
downloads, per-analysis logs and reports under that base. It defaults to the
analysis repository. `~` is expanded; relative paths resolve against
`CI_ANALYSIS_REPO`, regardless of where the bot is launched. Spaces are supported.
Interactive runs and `/fetch` use `<output_dir>/YYYY-MM-DD/`; periodic cases
and rounds keep the layouts below under that same base. The bot creates the
directories and passes `CI_ANALYSIS_OUTPUT_DIR` and the exact `RUN_DIR` to
analysis subprocesses, with Codex directory access for a custom destination.
Service logs and operational state still use `SLACK_BOT_LOG_DIR` and
`SLACK_BOT_STATE_DIR`. Restart the bot after changing the setting. Existing
artifacts are kept in their original location; this setting affects new runs.

## Using it

| Message | What happens |
|---|---|
| `@bot help` | lists skills and usage |
| `@bot /trtllm-main-failures-analysis review test failures of case unittest/x.py::test_y` | runs that skill with the rest as the request (unique prefix ok: `/trtllm-main …`) |
| `@bot what's breaking on trtllm main in the last day?` | plain question; Codex picks a skill itself if one matches |
| reply in the thread | resumes the same Codex session (`codex exec resume <session_id>`) |
| reply `stop` | cancels the running request in that thread |
| `/fetch [days]` | runs `fetch_failures.py --days N` directly (default 7; windows snap to 1/2/7/30) and posts the triage table; JSON lands in `<output_dir>/<today>/` |
| `/analyze [days] [extra]` | runs the main-failures skill for the last N days (default 1, report-only); the report is posted in the thread **and DM'd to the requester** |
| `subscribe` / `/subscribe` | registers the requesting Slack user for periodic alerts and results |
| `unsubscribe` / `/unsubscribe` | removes the requesting user's notification subscription |

Slash commands post a visible anchor message (`:zap: @you ran /analyze 1`)
and use its thread for progress and the result, so follow-ups and `stop` work
the same way as for mentions. `/fetch help` or `/analyze help` prints usage.

One request per thread at a time; `SLACK_BOT_MAX_CONCURRENT` (default 2)
caps parallel Codex runs, extra requests wait and say so. A progress line is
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

Each case has a separate folder under the configured output base's UTC date directory.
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
the configured `codex_skills/trtllm-main-failures-analysis/SKILL.md`. The bot collects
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
configured subscribers. The monitor shares the Codex concurrency limit with interactive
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

## Case tracking history

Every new queued case gets a durable record in
`<CI_ANALYSIS_OUTPUT_DIR>/case_tracking_history.json`, keyed by
`(entity_name, platform)`. This file is separate from the processed-case list:
removing a case from the dashboard never removes its history. Reappearances
and retries append new attempts to the same record.

Each entry has first/last observation times, a `current` tracking snapshot,
and a chronological `history` of discoveries, tracking checks before/after
analysis, and analysis outcomes. Snapshots include:

- `active_nvbugs`, `inactive_nvbugs`, and `unknown_nvbugs`, with bug IDs, URLs,
  observed lifecycle status, and available creation dates.
- `waive_status.is_waived` / `status`, with the live check or dashboard source.
- `waive_status.active_prs`, plus inactive/unknown PR references and lookup
  status. An open PR must target main and have verified case/platform scope;
  an open waive PR does not mean the case is already waived.
- Lookup errors and UTC observation timestamps, so unavailable data is never
  represented as a verified absence of bugs or PRs.

`fetch_case_tracking.py` performs read-only lookups using known associations,
previous observations, current artifacts, and GitHub case-name searches with
added waive-line verification. Search-based PR discovery is partial rather
than a guarantee of exhaustive coverage. `NVBUGS_API_TOKEN` (or `NVBUGS_TOKEN`)
is needed to verify bug lifecycle status. GitHub authentication uses
`GH_TOKEN`, `GITHUB_TOKEN`, or `~/.config/github/credentials.json` when available.
Failures are recorded as unknown and do not prevent the case investigation.

Each attempt also keeps `tracking_before_analysis.json`,
`tracking_after_analysis.json` when available, and the latest
`tracking_status.json` with its evidence. The service owns the history file;
workers read the tracking snapshot when recommending actions. History updates
are locked and atomic, and disk cleanup preserves the JSON history. Existing
NVBug/waive-PR creation settings remain logging-only; history lookups perform
no external mutations.

## Timed tracking refresh

A separate worker runs immediately on startup and every 10 minutes, independently
of the main-break discovery/analysis worker:

```dotenv
SLACK_BOT_TRACKING_REFRESH_ENABLED=true
SLACK_BOT_TRACKING_REFRESH_INTERVAL=600
```

It rechecks the history's known NVBug and waive-PR references, caching shared
lookups within each cycle. It reads current
`tests/integration/test_lists/waives.txt` from NVIDIA/TensorRT-LLM main once
per cycle, matching the case and `full:` platform scope. Main's file is the
primary waive-status source; a verified merged waive PR supplies merge evidence
when the file cannot be fetched. An open PR alone never sets `is_waived=true`.
Unsupported scope information remains unknown.

The worker removes merged PRs and explicitly closed NVBugs from the current
tracking lists. A PR closed without merging remains recorded for follow-up.
Resolved/fixed bugs are retained until their lifecycle status explicitly says
closed. Unknown references remain tracked if lookup credentials or APIs fail.
Earlier observations remain available while the case has tracking references;
when no bug or PR references remain, the entire case entry is removed from
`case_tracking_history.json`, as requested. Cases with no references can be
removed without network access. An analysis worker can record a subsequent
observation if new tracking information is found.

Updates are locked and atomic. A scheduled result is skipped if an analysis
worker changed the same entry during the lookup. Missing or incomplete batch
results preserve unchecked entries. Long refreshes are bounded by
`SLACK_BOT_FETCH_TIMEOUT`; completed checks are checkpointed, and shutdown
terminates the batch subprocess. Latest counts/timestamp are saved in
`<CI_ANALYSIS_OUTPUT_DIR>/case_tracking_refresh_status.json`. This job refreshes
local tracking state; the optional waive-PR merger below can write to GitHub. It sends no Slack
notifications.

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

After all case analyses and Step 8 grouping finish, the bot saves
`notification_groups.json` for **all** round cases, including cases not
recommended for a waive and stage failures. Cases with the same verified
error signature are combined across tests/platforms; missing or conflicting
signatures stay separate. Whitespace and volatile hexadecimal addresses are
normalized when matching errors. Failed investigations remain separate and
retain their status.

The combined round report starts with a problem-summary table: failed case
names/platforms, introducing or conflicting PRs, fix PR/status, and a concise
failure reason. Causal PRs are kept separate from victim PR/build lists. Saved
commit evidence can resolve PR roles from analysis SHAs. Missing attribution
is shown explicitly rather than inferred from failing builds.

The bot invokes skill Step 11 once to compose `slack_message_<date>.md` from
that index and saved evidence. The single message has one `*G1. ...*` block
per error group, combining its member cases, error/reason, PRs/builds, actions,
waive state and status. Every group includes a `• *Cases:*` preview of actual
case names, at most 400 characters including any truncation ellipsis. The index
provides this preview; full names stay in the report. The service validates the
preview in each block. Every group must appear exactly once; member details
and PR/build lists are compressed as needed to fit 3,500 characters. No group
is sent separately. The service validates group coverage before delivery.
Each block must also contain nonempty `• *Introducing PRs:*`, `• *Fix PR:*`
and `• *Reason:*` lines. Semantic conflicts identify both PRs and explain their
interaction. Fixes state merged/open-proposed status separately from executed
recovery. An explicit `Not identified` or `Not attributed (infrastructure)` is
valid when evidence is missing; omitting a required field blocks delivery.

Scheduled discovery checks (10 minutes by default) do not notify subscribers,
including when new cases are found. Discovery, queued/running analysis,
unchanged checks and failed checks remain silent. Subscriber notification waits
until all cases in the round are processed and the grouped analysis is ready.

The notifier sends the completed round's saved message verbatim in one Slack post per
subscriber for the completed round, without chunking or Markdown conversion.
If composition fails or the file is missing/invalid, the round receipt records
the failure and the notifier does not send substitute content. Shutdown
suppresses notification. The
message artifact and `message.log` remain with the round report for review.
Email resolution uses the existing bot's `users:read.email` scope; DMs use
`chat:write` and `im:write`. Invalid recipients or Slack errors are logged
without blocking analysis or delivery to other subscribers.

## Permissions model

Headless runs default to `CODEX_APPROVAL_MODE=never` and the workspace-write
sandbox (`CODEX_SANDBOX_MODE`, default `workspace-write`). Requests requiring
approval fail rather than waiting for input.

When authorized for the service, set `CODEX_APPROVAL_MODE=auto-review` to use
`--approve-for-me`. This mode retains the workspace-write sandbox and routes
approval requests to automatic review. It requires
`CODEX_SANDBOX_MODE=workspace-write`. If sandbox initialization fails, the
worker may request review for the same necessary command using
`require_escalated`; rejected actions remain blocked. The bot never silently
disables sandboxing. A successful text reply alone does not verify tool execution.

`CODEX_NETWORK_ACCESS=true` allows internal CI queries within the workspace
sandbox. The output base is included using `--add-dir`.
`SLACK_BOT_ALLOWED_USERS` restricts who can trigger requests. Slack tokens are
blanked in child environments. `CODEX_TIMEOUT_SECONDS` defaults to 3600.
Claude configuration variables are no longer used.

The runner follows the official [non-interactive Codex documentation](https://developers.openai.com/codex/noninteractive).

## Waive PR Merge when ready

Set `SLACK_BOT_WAIVE_PR_AUTO_MERGE_ENABLED=true` to let the timed tracking
refresh handle verified active waive PRs every 600 seconds. The shared GitHub
credential needs repository write permission. The service checks that the PR
is open, targets main, is not a draft, and changes only
`tests/integration/test_lists/waives.txt`. It requires a complete passing check
rollup on the current head, including at least one actual successful check;
empty, pending, failed or incomplete CI does not enable merging.

Once CI passes, the service enables GitHub's **Merge when ready** using the
expected head SHA. If GitHub already considers the PR fully ready, it performs
a normal merge immediately. GitHub enforces required reviews, CI and branch
rules; there is no administrator bypass. A changed head rejects the request.
PRs already in auto-merge are not resubmitted. Confirmed merged PRs are removed
from active history; remaining bug references stay tracked. Lookup/permission
errors preserve the PR and are retried on later checks.

`waive_pr_merge_status.json` under `CI_ANALYSIS_OUTPUT_DIR` records each check's
outcome. Active history records `merge_status: "Merge when ready"` while the
PR waits. The skill's standalone refresh helper remains GET-only; GitHub
mutations belong exclusively to this configured service feature.

## Disk-full recovery

If a bot write or failed subprocess reports `No space left on device` /
`ENOSPC`, the bot deletes the oldest half of eligible downloaded files under
`CI_ANALYSIS_OUTPUT_DIR`, ordered by modification time (rounded up for an odd
file count). Eligible files are cached materials in `artifacts/`, `pbss/`,
`downloads/`, or `downloaded-materials/`, plus downloaded archives in dated
run trees. Markdown reports, JSON/JSONL analysis records, operational state,
symlinks, and files in currently active analysis directories are retained.
Cleanup never follows symlinks or removes files outside the output base.

The bot logs the removed-file count and reclaimed bytes. It performs at most
one cleanup and one retry per failing operation. Disk-full errors in Codex
tool events are detected while the worker is running; if cleanup succeeds,
the bot resumes the same session once to finish incomplete work. Completed
external actions are not requested again. A successful report merely quoting
a remote CI disk-full error does not trigger cleanup. If there are no eligible
files or space is still exhausted after retry, the operation reports failure
without repeatedly deleting more material.

## Tests

```bash
slack_bot/.venv/bin/python -m pytest slack_bot/tests -q
```


## NVBug repair tracking

A separate job runs immediately at service startup and every
`SLACK_BOT_REPAIR_INTERVAL` seconds (default 600). Set
`SLACK_BOT_REPAIR_ENABLED=false` to disable it. It does not create bugs or
waive PRs and is independent of Step 8's logging-only workflow.

Discovery covers known case-history bug references, the dashboard's widest
supported Main Break window (30 days, including stage detections), and explicit
bug links in effective main-branch `waives.txt` rules. This is a bounded inventory,
not a guarantee of every historical main-break NVBug. Unreferenced older bugs
require an additional authoritative source. Discovery failures are recorded in
`nvbug_repair_refresh_status.json`; unknown bug/PR lookups suppress dispatch.
`NVBUGS_API_TOKEN` (or `NVBUGS_TOKEN`) is required to verify open bug status;
GitHub access must permit complete PR searches and file listings.

`<CI_ANALYSIS_OUTPUT_DIR>/nvbug_repair_status.json` has one active record per
bug, with repair `status` (`open`, `to-fix`, `in-fix`, or `inactive`),
`fix_pr_url` when known, separate NVBug lifecycle state, case identities,
lookup timestamps, dispatch state, and blockers. It finds PRs targeting main
with an explicit bug ID in title/body. Any matching open PR suppresses a new
repair, including a pending waiver. A merged waiver-only or Markdown-only PR
is not treated as a repair. A fix candidate must change another file; this
classification is conservative and is not a semantic proof of the repair.

`open` means awaiting repair. `to-fix` means a repair is queued or running
without an open fix PR. `in-fix` means a fix PR is open, including when the
repair service reports success. `fixed` is reserved for a merged fix PR and
stored in the completion receipt. Existing active records using the older
status meanings are normalized on the next refresh.
Failed or unavailable lifecycle lookups preserve the current repair and NVBug
lifecycle states. Lookup availability and errors are recorded separately;
`unknown` is not a local repair status. New bugs start as `open`. Legacy
`unknown` repair records migrate to `open`, `to-fix`, or `in-fix` according to
their recorded repair run and fix PR.

When a fix PR merges, the job deletes the bug's active repair record and
entire associated entries from `case_tracking_history.json`. A separate
`nvbug_repair_completed.json` receipt retains `status: fixed`, the PR link and
merge time, preventing redispatch while the NVBug's closure or dashboard state
lags. Completed receipts also let cleanup finish after interruption. A reopened
bug needing another repair requires deliberate reconciliation of this receipt.
No NVBug lifecycle fields are changed by this service.

Configure the actual repair-bot invocation as an adapter command (no shell):

```dotenv
SLACK_BOT_REPAIR_COMMAND_JSON=["/absolute/path/to/repair-bot-adapter"]
SLACK_BOT_REPAIR_TIMEOUT=120
```

An empty command tracks only. The adapter reads one JSON object on stdin:

```json
{"bug_id":"7075057","bug_url":"https://nvbugs/7075057","repository":"NVIDIA/TensorRT-LLM","base_branch":"main","cases":[{"entity_name":"test_example","platform":"CPU"}],"idempotency_key":"trtllm-main-nvbug-7075057"}
```

It must atomically deduplicate `idempotency_key` at the repair service and
return one JSON object on stdout:

```json
{"accepted":true,"idempotency_key":"trtllm-main-nvbug-7075057","pr_url":"https://github.com/NVIDIA/TensorRT-LLM/pull/12345"}
```

`pr_url` is optional until created and is verified through GitHub before use.
The local registry uses a process lock and reserves each request durably before
invocation. Accepted requests without PRs, timeouts and ambiguous failures are
not automatically dispatched again; they await PR discovery or manual
reconciliation. This prevents multiple repair processes during delivery races
and failures. A PR closed without merging remains for follow-up rather than
causing an automatic duplicate repair.

For read-only inventory/reconciliation without repair dispatch:

```bash
slack_bot/.venv/bin/python -m slack_bot.repair_tracking
```

Add `--dispatch` to request repairs through the configured adapter. This still
requires verified open bugs and successful PR lookups; the regular timed job
uses the same checks. Review the output files for per-bug blockers.


### Native repair-bot v2 API

The existing repair service can be used directly, instead of a custom adapter:

```dotenv
SLACK_BOT_REPAIR_API_URL=https://tensorrt-llm-repair-bot.sc2-paas.nvidia.com/v2
```

Its own Search page uses these endpoints (verified against the site's shipped
JavaScript and FAQ): `POST /api/search` with `{"bug_ids":"7078608,7075057"}` reads
bug state plus the latest run; `GET /api/runs` lists runs; `GET /api/runs/<id>`
reads details; `POST /api/fix` queues a repair using a `bug_ids` array, `titles`
and `severities` maps, `fixer` and `reviewer` options, and `monitor` boolean.
The service supplies its NVBugs credentials; a local `NVBUGS_API_TOKEN` is
optional in this mode. Unknown or missing search results still block dispatch.

The native client reads cached states through `POST /api/bug-states` and runs
through `GET /api/runs`. Cached lifecycle states older than 30 minutes remain
unknown; immediately before dispatch, `POST /api/search` refreshes the complete
bug record and checks for an existing active run
again immediately before dispatch, and reads main's complete open-PR list once
per pass. Known repair-service PR links are verified directly through GitHub;
GitHub is authoritative for current open/merged state because the service's
saved run records may be stale. A failed/incomplete PR inventory prevents new
repairs. A fresh GitHub search runs just before dispatch to catch new PRs.
Read-only preflight failures can retry; uncertain repair POST outcomes cannot. Queued/running/awaiting-decision/monitoring runs are adopted without
queueing another process. Native API responses are recorded on the bug entry.
A successful or adopted fix with an open PR is recorded as `in-fix`; the active
entry is removed after GitHub confirms merge.
Merged fix PRs are also removed from current case-history PR references, including
cases that reference only the PR. Cases with no remaining bug or PR references
are removed; unrelated references and historical observations are retained.
Completion receipts retry this cleanup after an interrupted refresh.

Requests select the observed worker's Codex model setup (Fixer:
`openai/openai/gpt-6.1-sol`, Reviewer: `openai/openai/gpt-6-astra`). `monitor` is
false, which does not request immediate monitoring. The remote service can
later enroll its own PR automatically and run CI, merge and close the bug when
its requirements pass; this field is not a permanent manual-merge guarantee.
The native endpoint deduplicates active runs; unlike
custom adapters, its published UI contract has no idempotency-key parameter.
The local durable dispatch reservation and uncertain-outcome suppression remain
in force. The client never retries a fix POST automatically.


### Logging-only repair mode (default)

`SLACK_BOT_REPAIR_DISPATCH_ENABLED=false` disables repair dispatch globally,
including the scheduled job and one-shot `--dispatch` calls. The job continues
read-only bug/PR checks and the requested local cleanup for verified merged fixes.
It writes `nvbug_repair_requests_log.json` under `CI_ANALYSIS_OUTPUT_DIR`, with
one record per candidate NVBug (including explicit inactive/unknown lifecycle
state): case names, fixing status, fix/open PR links,
existing run ID, observation timestamp, proposed action and skip reason.
An open bug associated with a main break is a repair candidate; a fresh lifecycle
verification or a confirmed root cause is not required for candidate listing.
Unknown lifecycle observations remain candidates unless explicitly inactive.
`is_candidate` records this membership, and `propose_repair` excludes existing
open PRs, active runs and pending dispatch reservations. `proposed_repair_count`
counts these proposals. `would_trigger` separately records dispatch eligibility
at the last check; it submits nothing.
The log is refreshed each cycle; the persistent status registry remains separate.

To enable dispatch later requires explicitly setting
`SLACK_BOT_REPAIR_DISPATCH_ENABLED=true` and restarting the service. The CLI
also requires `--dispatch`; neither a configured API URL nor `--dispatch` alone
overrides the global disabled setting.

For automatic repair of newly detected main-break bugs, configure:

```dotenv
SLACK_BOT_REPAIR_ENABLED=true
SLACK_BOT_REPAIR_DISPATCH_ENABLED=true
SLACK_BOT_REPAIR_DISPATCH_NEW_ONLY=true
SLACK_BOT_REPAIR_API_URL=https://tensorrt-llm-repair-bot.sc2-paas.nvidia.com/v2
```

On restart, existing repair-registry entries without a dispatch-scope marker
become the backlog baseline and remain proposals. A bug newly added to the
registry is eligible for one repair request after a successful open-bug lookup
and PR/run checks, normally within the next 600-second repair refresh. Its
eligibility survives restarts and transient lookup failures. Open PRs, active
runs, uncertain submissions, merged-fix receipts and remote `outside_trtllm`
outcomes prevent duplicate or inappropriate requests. The latter is a terminal
remote outcome requiring an external owner; it retains local `open` status
with a blocker rather than being treated as a running repair.

## Reusable tools extracted from temporary scripts

Analysis helpers now live in both `skills/` (Claude source) and `codex_skills/`
(Codex distribution), under `trtllm-main-failures-analysis/scripts/`:

- `slack_message_preview.py` — standalone message case previews/validation.
- `github_evidence.py` — GitHub REST GET evidence using `github_config.py`.

If GitHub rejects a repository-scoped issue/PR search with HTTP 422 and its
repository-visibility error, the shared reader confirms the repository is
public and retries that search without credentials. Other errors retain the
HTTP status, API path and response body; the evidence CLI saves these details
to its output file and exits unsuccessfully. Private repositories never use
this anonymous fallback.
- `inspect_repair_bot.py` — read-only repair-site/API inspection.

Run these directly with Python, without the Slack bot environment:

```bash
python3 codex_skills/trtllm-main-failures-analysis/scripts/slack_message_preview.py --help
python3 codex_skills/trtllm-main-failures-analysis/scripts/github_evidence.py --help
python3 codex_skills/trtllm-main-failures-analysis/scripts/inspect_repair_bot.py --help
```

Both skill copies have identical helper implementations. The bot's round-message
code and legacy `slack_bot.tools` commands reuse the Codex copies through a small
loader; they do not keep separate copies of the formatting/network logic.
`repair-log` stays with the bot because it exports its durable registry schema;
`audit-scripts` stays a repository maintenance command. Fixed-case generators
and downloaded source snapshots remain archived as evidence.


From the repository root, run:

```bash
slack_bot/.venv/bin/python -m slack_bot.tools --help
```

These tools use existing shared implementations. They do not trigger repairs,
send Slack messages, or infer failure categories from a platform/name.

| Command | Purpose | External access |
|---|---|---|
| `preview-message` | Add/replace case-name previews using an existing grouping index; preserve all other message content | None |
| `repair-log` | Export saved repair state into a proposal log without refreshing APIs or pruning history | None |
| `repair-inspect` | Archive repair UI, JavaScript, FAQ, health, runs and optional bug details | Read-only HTTP; bug search is a read-only POST |
| `github-get` | Save a GitHub REST GET response using existing credentials | Read-only GitHub |
| `audit-scripts` | Inventory Python/shell files, hashes and hardcoded-path flags without running them | None |

Update and validate an existing Slack message. The grouping index may be a
service `notification_groups.json` or a saved `slack_message_case_previews.json`;
each group must provide its exact `group_id` and `members[].entity_name`:

```bash
slack_bot/.venv/bin/python -m slack_bot.tools preview-message \
  --groups-json /path/to/notification_groups.json \
  --message-file /path/to/slack_message.md \
  --out /path/to/slack_message_updated.md
```

Each preview is capped at 400 characters including truncation. Missing or
duplicate groups/members, duplicate Cases lines, and messages exceeding 3,500
characters are rejected before output is written. The tool preserves category,
reason, action, status and report lines; it does not regenerate investigation
conclusions or silently compress/drop them to make room.

Export the current repair log without any network calls or repair requests:

```bash
slack_bot/.venv/bin/python -m slack_bot.tools repair-log \
  --out-dir /path/to/export
```

`--state-json /path/to/nvbug_repair_status.json` selects another saved registry.
The export contains last-observed status, not refreshed status. A busy source
registry causes an immediate error; retry once its refresh finishes. Exporting
neither modifies source state nor performs merged-fix cleanup.

Capture repair-site evidence or a GitHub API response:

```bash
slack_bot/.venv/bin/python -m slack_bot.tools repair-inspect \
  --base-url https://tensorrt-llm-repair-bot.sc2-paas.nvidia.com/v2 \
  --bug 7075057 --out-dir /path/to/repair-inspection

slack_bot/.venv/bin/python -m slack_bot.tools github-get \
  --path repos/NVIDIA/TensorRT-LLM/pulls/22014 \
  --out /path/to/pr22014.json
```

The GitHub command saves a single response; it does not silently paginate or
claim complete search coverage. Use explicit `page`/`per_page` parameters when
needed. Credentials come from the same environment/configuration as the skills.
The repair inspector exposes no fix, cancel, monitor or administrative action.

Inventory artifacts without executing them:

```bash
slack_bot/.venv/bin/python -m slack_bot.tools audit-scripts \
  --root /path/to/analysis-materials \
  --root /path/to/a/temporary-helper.py \
  --out /path/to/script_inventory.json
```

Inventory is static triage, not a semantic correctness or safety audit. It skips
symlink files and dependency/cache directories and records hashes for duplicate
identification. Downloaded source/tests, fixed-case report writers, category
backfills and one-shot source patchers stay with their original evidence rather
than becoming generic tools. Reuse the existing `check_pr_test_history.py`,
`problem_commits.py`, `rebase_actions.py` and OpenSearch skill for their workflows
instead of replaying hardcoded wrappers from old case directories.
