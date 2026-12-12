# Topics browser walkthrough

These Playwright journeys use the distributed E2E stack, its licensed test organization and synthetic support conversations. Run them only against an isolated E2E stack. The fixture writes reports and sessions to the stack database and can send the corresponding spans to its test collector.

## Run

Build the checkout with the standard `bin/e2e` workflow. The frontend needs `VITE_TOPICS_TAB=on`, `VITE_TOPICS_EXPLORE=on` and `VITE_WHY_EXPLAINER=on`. The Insights hub flag can remain off. The E2E Compose files enable the corresponding backend reads. Use Node 22.18 or newer, the repository’s Playwright dependencies and Chromium. FFmpeg is needed only for video.

From `e2e/`, with the stack ready, run

```sh
E2E_INSIGHTS_TRACES=1 E2E_RECORD_VIDEO=1 E2E_INSIGHTS_FILTER=1 \
  yarn playwright test --config=demo/insights/playwright.config.ts \
  --output=test-results/insights-demo
```

For a shorter run, choose `--project=walkthrough` or `--project=explore`. The independent `filter` project is available when `E2E_INSIGHTS_FILTER=1`. It always sends synthetic spans. Each project signs in through the page in its own test organization.

## Evidence and limits

- **Walkthrough** seeds two completed 14-day reports. The report statistics, comparison and saved explanations are calculated from the fixture’s sessions. The browser opens Topics under Observe, picks the project, compares prompts, and checks the heatmap, map and examples. Check every session opens the project’s Ask composer with the selected topic. The sample label opens the original report in Insights. Returning to Topics opens Changes and the selected explanation. Video starts after sign-in.
- **Explore** reconciles the time controls and CSV with PostgreSQL counts and covers the empty lens, field picker, search, daily trends, system theme and phone layouts.
- **Filter** selects a real session through the Observe field picker, checks the server’s match against PostgreSQL, then checks the CSV, map and reset.
- **Source traces** use the test collector when `E2E_INSIGHTS_TRACES=1`. The walkthrough checks each ClickHouse session ID against the saved sample. Without that option the report is still visible, while Ask has no corresponding Observe population.
- The report fixture supplies topic assignments and synthetic text. It does not run paid discovery or claim that the proximity of map clusters represents embedding similarity. The Ask composer is checked before submission. The separate `flows/insights-hub/ask-run.spec.ts` exercises submission through the isolated provider.

## Continuous discovery and direct diagnosis

Enable `TOPICS_LIVE=on` on the backend and Temporal workers, `VITE_TOPICS_LIVE=on` on the web container, and the Topics switches above. Apply the tracer migrations through the installation's normal database bootstrap, then register Temporal schedules. The local embedding model and its runtime dependencies are described in [the MiniLM setup guide](../../../scripts/prepare-topics-minilm.md). Each project remains off until a user with write access enables it.

For the live proof, run from `e2e/` with the isolated distributed stack running.

```sh
E2E_INSIGHTS_LIVE=1 E2E_TOPICS_SEMANTIC=1 E2E_TOPICS_CONCURRENCY=1 \
E2E_RECORD_VIDEO=1 yarn playwright test \
  --config=demo/insights/playwright.config.ts \
  --project=live --project=topic-why --workers=2 \
  --output=test-results/insights-live
```

The live project starts with only OTLP inputs, no report or topic assignments. It checks discovery on 108 conversations and ingestion of another 12 through the periodic sweep. The concurrency check runs 20 authenticated overview reads, four at a time. The recorded journey abbreviates idle time.

The topic-why project uses the separate saved-report fixture to compare outcomes. It submits a scoped explanation, checks the persisted series and verifies the session IDs submitted for dataset creation. It opens simulation setup without launching a paid simulation. This fixture does not establish causal attribution from production data.

## Failure and recovery

Run these projects against the isolated stack with the same Topics switches.

```sh
E2E_CHANGE_JOURNEY=1 E2E_RECORD_VIDEO=1 yarn playwright test \
  --config=demo/insights/playwright.config.ts \
  --project=journey --project=observe-why \
  --output=test-results/topics-changes
```

The appointment journey compares three service versions over 900 synthetic sessions. It checks the rate drop and recovery, filters unresolved conversations, and starts a scoped explanation. It verifies the recorded tool changes and code revisions against the saved result. The Observe journey opens the project’s Changes view, returns to the span graph, and checks the measured error rates and recorded model, code and configuration changes. Neither fixture proves that one change alone caused the outcome.

## Operational limits

Basic mode uses local embeddings when available. It reports observed errors and avoids claims about unobserved resolution or sentiment. AI-assisted mode requires explicit opt-in. Estimates depend on the configured model and credit conversion. The monthly project cap is checked before processing a batch based on estimated spend. Actual token usage can vary. Reconcile pending credit events after an emitter outage.

The default daily limit is 20,000 units per project. Initial backfill is capped separately at 20,000 units over 30 days. A saved report can still analyze up to 1,000 sampled sessions. Turning off a rollout flag does not delete stored data. Pause the project from its settings to stop new processing, and follow the existing retention and erasure procedures for data removal.
