# Hourly Sentry silence monitor

`scripts/sentry_silence.py` queries Sentry `stats_v2` once per project for the last 24 complete UTC hours. It filters `category=error`, `outcome=accepted`, and uses `sum(quantity)`; the immediately preceding complete hour is the signal. A validated zero is `SILENT` (exit 1). Missing credentials, malformed responses, unavailable HTTP, duplicate/missing project IDs, and incomplete intervals are `UNAVAILABLE` (exit 2), never silence. A positive count is healthy (exit 0). Backend and frontend are checked independently, so one project can be silent while the other is healthy.

The scheduled workflow runs at minute 17 every hour, with an explicit `SENTRY_SILENCE_ENABLED=true` repository variable opt-in. It sends one Slack notification on either silence or unavailable status through `SENTRY_SILENCE_SLACK_WEBHOOK`. Configure repository variables `SENTRY_ORG`, `SENTRY_REGION` (empty for sentry.io, or the supported Sentry region), `SENTRY_BACKEND_PROJECT_ID`, and `SENTRY_FRONTEND_PROJECT_ID`; configure the read-only `SENTRY_STATS_TOKEN` and webhook as secrets. The workflow intentionally does not mutate Sentry or suppress events.

## Limitations

- This measures accepted error events only. It does not prove that all event categories, projects, or client SDKs are healthy.
- Sentry stats can lag intake; a zero is only a validated zero for the requested complete UTC hour.
- A monitor failure is deliberately a separate state and notification from a valid zero.
- GitHub Actions scheduling is best effort and can be delayed. Run `workflow_dispatch` for an immediate check.
- The fake HTTP server in `scripts/test_sentry_silence.py` records every request and is the only test transport; tests never use production credentials or endpoints.
