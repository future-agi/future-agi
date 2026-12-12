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

- **Walkthrough** seeds two completed 14-day reports. The report statistics, comparison and saved explanations are calculated from the fixture’s sessions. The browser opens the prompt split, heatmap, map, examples, Ask composer, report and Why view. Video starts after sign-in.
- **Explore** reconciles the time controls and CSV with PostgreSQL counts and covers the empty lens, field picker, search, daily trends, system theme and phone layouts.
- **Filter** selects a real session through the Observe field picker, checks the server’s match against PostgreSQL, then checks the CSV, map and reset.
- **Source traces** use the test collector when `E2E_INSIGHTS_TRACES=1`. The walkthrough checks each ClickHouse session ID against the saved sample. Without that option the report is still visible, while Ask has no corresponding Observe population.
- The report fixture supplies topic assignments and synthetic text. It does not run paid discovery or claim that the proximity of map clusters represents embedding similarity. The Ask composer is checked before submission. The separate `flows/insights-hub/ask-run.spec.ts` exercises submission through the isolated provider.
