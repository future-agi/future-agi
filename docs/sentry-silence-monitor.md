# Hourly Sentry intake watch

This opt-in GitHub Actions check alerts Slack when **either `core-backend` or `frontend` accepted no production errors in the most recent 60-minute window**. No application worker, Sentry alert, DSN, or synthetic error is involved.

## Enable

1. Verify that both Sentry projects are **dedicated to production**. Organization `stats_v2` does not filter by SDK environment. If a project receives staging traffic, this check could be green while production is silent; do not enable it for a shared project.
2. On the repository with the workflow on its default branch, set these Actions **variables**:

   | Name | Value |
   |---|---|
   | `SENTRY_ORG` | Organization slug |
   | `SENTRY_BACKEND_PROJECT_ID` | Positive numeric project ID for `core-backend` |
   | `SENTRY_FRONTEND_PROJECT_ID` | Distinct positive numeric project ID for `frontend` |
   | `SENTRY_REGION` | Leave unset for `sentry.io`; `us`, `us2`, or `de` select the corresponding regional Sentry host |

3. Add two Actions **secrets**: `SENTRY_STATS_TOKEN` (read-only, with access to organization stats and both projects) and `SENTRY_SILENCE_SLACK_WEBHOOK` (an HTTPS Slack incoming webhook for the on-call channel). Do not use a project DSN or a write-capable release token.
4. Set the repository variable `SENTRY_SILENCE_ENABLED=true`. Dispatch **Sentry intake watch** on the default branch to verify permissions, project mapping, and the reported hour. Set the variable to `false` to disable. The pull request job only runs `python3 scripts/test_sentry_silence.py` against a local recording HTTP server; it never gets either secret.

## Interpret an alert

Every ten minutes (at :02, :12, … UTC), the script queries each project separately for the last six completed ten-minute buckets. It requests an ungrouped `sum(quantity)` with `category=error`, `outcome=accepted` and `interval=10m`. The returned window and six timestamps must match the request. Sentry installations that do not support sub-hour outcome resolution report UNAVAILABLE, not zero. Transactions, replays, client discards, and rate-limited attempts cannot mask silence.

- **HEALTHY**: Sentry returned a positive accepted count. No Slack notification if both projects are healthy.
- **SILENT**: a validated zero for the requested hour. The aggregate must actually be present, and the six counts must sum to the total; missing data is never treated as zero. Compare incoming vs dropped outcomes and pod logs; silence alone does not prove quota exhaustion or justify suppressing errors.
- **UNAVAILABLE**: configuration, access, network, or response validation failed. Check the Actions run, token/project scope, rate limits, and Sentry API status; do not interpret this as an intake outage. Both project results are retained. Exit codes: `0` all healthy, `1` silence, `2` unavailable (even if the other project is silent).

Slack receives a message on state changes and on recovery. A serialized default-branch job caches only the last notified project states (no secrets, counts or report content). If the cache is evicted a continuing incident can notify again. Failed delivery is not recorded, so a later check can retry. The Actions job stays red for a silent project or unavailable check.

A quiet production project can genuinely have zero errors. Conversely, one accepted error does not prove every SDK/region is healthy. The offset allows some time for stats to settle. In normal scheduling, detection is quantized to ten minutes; ingestion lag and delayed or skipped workflow runs affect this. It does not backfill historical incidents. A disabled/stalled scheduler or broken webhook cannot page through this workflow; monitor missed runs independently if required.
