# trtllm-main-failures-analysis

Claude Code skill + agents for analyzing TensorRT-LLM main-branch CI breaks
("Main Break" detections on the internal trtllm-infra stability report), with
a per-run report, failure-type dispatch to handlers, optional publishing to a
Confluence case log / Google Sheet, and optional Slack notifications.

## Layout

```
skills/trtllm-main-failures-analysis/
  SKILL.md            # the workflow
  scripts/            # every access to the dashboard / ci_report / Confluence / Sheets / Slack
  evals/
agents/
  ci-jenkins-log-navigator.md    # recovers failing case + full error from Jenkins/Blue Ocean/PBSS/JUnit artifacts
  ci-regression-verifier.md      # diff-level True/False verdict for one candidate PR/commit
  ci-failure-onset-bisector.md   # history of one case for one error signature: first build/PR/base commit, bounded range
  semantic-conflict-analyzer.md  # measures a two-PR semantic-conflict main break
```

Copy `skills/trtllm-main-failures-analysis/` into `.claude/skills/` and
`agents/*.md` into `.claude/agents/` of the project directory where Claude
Code runs; the skill is then invoked automatically for questions like "what's
breaking on trtllm main", or explicitly with `/trtllm-main-failures-analysis`.

## Workflow (SKILL.md)

| Step | What |
|---|---|
| 1 | Known builds from the publish targets (when publishing) |
| 2 | CI-status watermark and incremental fetch window (when publishing without an explicit window) |
| 3 | `fetch_failures.py --days N` (and `--include-stages`) — Main Break groups |
| 4 | Triage (confidence, waived, platform/file clustering) |
| 5 | `fetch_execution_details.py` — per-execution waive/bug/error from ci_report |
| 6 | Analyze full errors, PR diffs and main history; record `analysis_<slug>.json` |
| 7 | Dispatch failure handlers and record `actions_<slug>.json` |
| 8 | `ensure_waive_bugs.py` — log verified failure groups locally; no nvbug or waive PR operations |
| 9 | Write the markdown report |
| 10 | Publish cases to Confluence and/or Google Sheet (only on request) |
| 11 | Slack DM (only on request) |

Every run writes materials and the full report into
`${CI_ANALYSIS_OUTPUT_DIR:-.}/YYYY-MM-DD/` (UTC). Set
`CI_ANALYSIS_OUTPUT_DIR=/path/to/analysis-results` to choose a base directory,
or supply `RUN_DIR=/path/to/exact-run` in the environment or request for one
specific run. Paths may contain spaces; quote them in shell commands. Dated
run directories are git-ignored here. The Slack bot reads the same base
setting from its environment or `slack_bot/.env`.

## Credentials (never committed)

- Step 8 logs groups without NVBugs credentials or API access. See [group logging workflow](skills/trtllm-main-failures-analysis/references/waive-tracking-bugs.md).
- Confluence: `~/.config/confluence/credentials.json` — `{"email": ..., "api_token": ...}`
- Google Sheets: `~/.config/gsheets/apps_script.json` (preferred) or `service_account.json`, or re-scoped gcloud ADC
- Slack: `~/.config/slack/credentials.json` — `{"bot_token": "xoxb-..."}` (`chat:write`, `users:read.email`)

## Notes learned the hard way

- The dashboard's per-execution timestamps are US-Pacific (UTC−7); ci_report `job_info.ts_created` is UTC.
- Test-history is capped at 30 days regardless of the requested range.
- Bound regressions by each build's true `main` base (GitHub merge-base of the tested head), never by the PR's `baseRefOid` or by wall clock.
- Blue Ocean stage logs keep only the last ~200 lines and expire after ~a week; ci_report `_pbss_log` and the Artifactory JUnit archive survive longer.
- Stage-kind detections are investigated (log navigation) whenever a window has no test-kind breaks, a stage recurs, or it has no explaining comment.
