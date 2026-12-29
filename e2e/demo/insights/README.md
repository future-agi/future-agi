# Insights browser walkthrough

These Playwright journeys use the distributed E2E stack, its licensed test organization and synthetic support conversations. Run them only against an isolated E2E stack. The fixture writes reports and sessions to the stack database and can send the corresponding spans to its test collector.

## Run

Build the checkout with the standard `bin/e2e` workflow. The frontend needs `VITE_INSIGHTS_HUB=on`, `VITE_TOPICS_TAB=on`, `VITE_TOPICS_EXPLORE=on` and `VITE_WHY_EXPLAINER=on`. The E2E Compose files enable the corresponding backend reads. Use Node 22.18 or newer, the repository’s Playwright dependencies and Chromium. FFmpeg is needed only for video.

From `e2e/`, with the stack ready, run

```sh
E2E_INSIGHTS_TRACES=1 E2E_RECORD_VIDEO=1 E2E_INSIGHTS_FILTER=1 \
  yarn playwright test --config=demo/insights/playwright.config.ts \
  --output=test-results/insights-demo
```

For a shorter run, choose `--project=walkthrough` or `--project=explore`. The independent `filter` project is available when `E2E_INSIGHTS_FILTER=1`. It always sends synthetic spans. Each project signs in through the page in its own test organization.

## Evidence and limits

- **Walkthrough** seeds two completed 14-day reports. The report statistics, comparison and saved explanations are calculated from the fixture’s sessions. The browser opens Observe → Insights, chooses the project on the Topics tab, compares prompts and checks the heatmap, map and examples. Check every session opens the Ask tab with the selected topic. The sample label opens the exact run in the Insights tab. Project changes opens the weekly list and the saved explanation. Video starts after sign-in.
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

The appointment journey compares three service versions over 900 synthetic sessions. It checks the rate drop and recovery, filters unresolved conversations, and starts a scoped explanation. It verifies the recorded tool changes and code revisions against the saved result. The Observe journey opens Project changes in Insights, returns to the span graph, and checks the measured error rates and recorded model, code and configuration changes. Neither fixture proves that one change alone caused the outcome.

## Error states for recording

The Topics landing has error, notice and Retry states that a healthy stack never shows. `manage.py topics_fault` makes one read fail for a while so they can be recorded. Overview and changes then answer the product's own 503, and an Explore view fails inside its calculation, which the page shows as "Could not draw this view."

The switch is test-only and locked four ways. It opens only on the E2E settings (`tfc.settings.e2e`), with `TOPICS_FAULT_SWITCH=1` on the backend container (the E2E Compose file passes it through, off by default), `ENV_TYPE` local or test, and an install that is not hosted. The command also needs the shared Redis cache: it refuses a cache local to one process, which the API workers would never see.

Start the stack with `TOPICS_FAULT_SWITCH=1` and Topics live. The project id is the one in the page's address, `/dashboard/insights/<project id>/topics`. The backend container's startup guard lets only `shell` run there, so pass each command to it on stdin, as for the demo seed:

```sh
printf '%s\n' 'from django.core.management import call_command' \
  'call_command("topics_fault", "overview", "--seconds", "90", "--project", "<id>")' |
  docker compose exec -T -e NO_STARTUP_DB_MUTATIONS=false backend python manage.py shell
```

The steps below write each command as `topics_fault <arguments>`; pass those arguments to `call_command` the same way.

- Always pass `--project`, and `--view` for Explore, so other recordings on the stack are not affected. An arming expires by itself after `--seconds` (at most 600), and must outlast the page's one automatic retry.
- Run `topics_fault --clear` after each shot. `topics_fault --status` shows what is armed. Each command prints one JSON line.

**Topics kept through a failed refresh**

1. Open the landing and let it load.
2. Run `topics_fault overview --seconds 90 --project <id>`.
3. Within 30 seconds the page reads the next window and "Couldn't refresh. These are the last topics read." appears over the table, with Retry.
4. Run `topics_fault --clear overview`, then click Retry. The note goes.

**Nothing read yet**

1. Run `topics_fault overview --seconds 90 --project <id>`.
2. Pick Past 30D, a period not opened in this tab. "Could not read live topics" shows with Retry.
3. Run `topics_fault --clear overview`, then click Retry. The table loads.

**What changed could not be read**

1. Open the landing (Past 7D).
2. Run `topics_fault changes --seconds 120 --project <id>`.
3. Pick Past 30D, a period not opened in this tab. The table loads, and Worth your attention shows "Couldn't read what changed." with Retry instead of a lead card. A period read before keeps its cards silently.
4. Run `topics_fault --clear changes`, then click Retry. The lead card returns.

**An Explore view that could not be drawn**

1. Run `topics_fault explore --view spend --seconds 120 --project <id>`.
2. Open the Spend tile. "Could not draw this view." shows with Retry. The other tiles still draw.
3. Run `topics_fault --clear explore`, then click Retry. The rows appear.

**Hardest hit at once**

The periodic sweep works out the Hardest hit view ahead for the landing's default view (Past 7D, no filters) of a project whose landing was read in the last 7 days. It needs the Temporal workers with `TOPICS_LIVE=on` and the sweep schedule registered. On a fresh stack, open the landing about two minutes before opening that tile, so one sweep has run. Its counts can differ slightly from the table's, because the copy it serves may be up to 15 minutes older than the page's window. Other periods and filtered views are read when opened.

## Operational limits

Basic mode uses local embeddings when available. It reports observed errors and avoids claims about unobserved resolution or sentiment. AI-assisted mode requires explicit opt-in. Estimates depend on the configured model and credit conversion. The monthly project cap is checked before processing a batch based on estimated spend. Actual token usage can vary. Reconcile pending credit events after an emitter outage.

The default daily limit is 20,000 units per project. Initial backfill is capped separately at 20,000 units over 30 days. A saved report can still analyze up to 1,000 sampled sessions. Turning off a rollout flag does not delete stored data. Pause the project from its settings to stop new processing, and follow the existing retention and erasure procedures for data removal.
