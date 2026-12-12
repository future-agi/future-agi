import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import {
  browserErrors,
  shot,
  UI_READY,
  LIST,
  SESSIONS,
  type TracePage,
  type SessionPage,
} from "./native-source";
import { nativeCaptureStages } from "./native-capture-stages";

test.use({ viewport: { width: 1440, height: 900 } });

test(
  "OBS-E2E-054: native source accounting retains exact usage and known, zero and unknown costs",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "OBS-E2E-054",
      area: "observe",
      userGoal:
        "A developer trusts native trace accounting and can filter and sort costs without treating unknown as zero",
      steps: [
        "read parent-only native trace and session list coverage, deliver children later, then replay identical IDs",
        "ingest synthetic Copilot and Gemini trees plus a legacy control, including duplicate delivery",
        "verify exact source identities, normalized counters and session grouping in storage",
        "read exact trace membership and known, zero and unknown costs in the desktop grid",
        "filter by trace name and by zero or positive cost",
        "sort positive costs and the full set both ways, replaying each captured API request",
      ],
      backendChecks: [
        "root-only, late-child and replay lists keep observed request counts 0, 3, 3 with coverage unknown and unchanged source summary presence",
        "source IDs, parents, normalization profiles, summary counters and sanitized event attributes persist exactly",
        "trace API totals and grid distinguish zero from unknown costs",
        "session fallback and explicit identities match exact source membership",
        "filtered and sorted API, replay and DOM IDs match independent expected sets and order, with exact counts and no lower-bound marker",
      ],
    }),
  },
  async ({ page, request, actor, probe }, testInfo) => {
    // Three capture stages (SPAN_VISIBLE 45s), 8 UI_READY action chains, 60s I/O headroom.
    // The independent seeded accounting checks run in native-accounting-filters-and-sorts.spec.ts.
    test.setTimeout(45_000 + 8 * UI_READY + 60_000);
    page.setDefaultTimeout(UI_READY);
    const checkBrowser = browserErrors(page, testInfo);
    try {
      // Pin list-specific UI readback, not merely a detail warning. The stored
      // source totals remain 42925/146/17 while observed requests change 0→3.
      for await (const stage of nativeCaptureStages(
        request,
        actor,
        probe,
        testInfo,
      )) {
        await test.step(`native capture lists ${stage.stage}`, async () => {
          const coverage = {
            scope: "observed_requests",
            source_summary_present: true,
            request_count: stage.count,
            coverage_unknown: true,
          };
          const [traces, sessions] = await Promise.all([
            actor.api.get<TracePage>(LIST, {
              project_id: stage.projectId,
              page_number: 0,
              page_size: 25,
              filters: "[]",
            }),
            actor.api.get<SessionPage>(SESSIONS, {
              project_id: stage.projectId,
              page_number: 0,
              page_size: 25,
            }),
          ]);
          expect(traces.result.table.map((r) => r.trace_id).sort()).toEqual(
            [stage.traceId, stage.legacyTraceId].sort(),
          );
          expect(traces.result.trace_capture_coverage).toEqual({
            [stage.projectId]: { [stage.traceId]: coverage },
          });
          const row = traces.result.table.find(
            (r) => r.trace_id === stage.traceId,
          )!;
          expect([row.total_tokens, row.cost]).toEqual([
            stage.tokens,
            stage.cost,
          ]);
          const legacy = traces.result.table.find(
            (r) => r.trace_id === stage.legacyTraceId,
          )!;
          expect([legacy.total_tokens, legacy.cost]).toEqual([10, 0.05]);
          const session = sessions.result.table.find(
            (r) => r.session_id === stage.sessionId,
          )!;
          expect([
            session.total_tokens,
            session.total_cost,
            session.total_traces_count,
          ]).toEqual([stage.tokens, stage.cost, 1]);
          expect(session.capture_coverage).toEqual(coverage);
          await testInfo.attach(`capture-lists-${stage.stage}`, {
            body: JSON.stringify({ traces, sessions }),
            contentType: "application/json",
          });
          const costValue = stage.cost === 0 ? "$0.00" : "Unknown";
          const costLabel = `${costValue}*`;
          const tokenLabel =
            stage.tokens === 0 ? "0 tokens*" : "43,071 tokens*";
          for (const [path, rowId, costCol, tokenCol] of [
            ["llm-tracing?tab=traces", stage.traceId, "cost", "total_tokens"],
            ["sessions", stage.sessionId, "total_cost", "total_tokens"],
          ]) {
            await page.goto(`/dashboard/observe/${stage.projectId}/${path}`, {
              waitUntil: "domcontentloaded",
            });
            const identityCol =
              costCol === "cost" ? "trace_name" : "session_id";
            await expect(
              page.locator(
                `.clean-data-table:visible .ag-row[row-id="${rowId}"] [col-id="${identityCol}"]`,
              ),
            ).toBeVisible({ timeout: UI_READY });
            // Session tokens are hidden by default (helper.py); use the actual
            // Display picker and keep only three columns to avoid virtualization.
            await page
              .getByRole("button", { name: "Display", exact: true })
              .click();
            await page.getByText("View columns", { exact: true }).click();
            const popup = page.locator(".MuiPopover-paper:visible").filter({
              has: page.getByPlaceholder("Search", { exact: true }),
            });
            const labels =
              costCol === "cost"
                ? ["Trace Name", "Tokens", "Total Cost"]
                : ["Session Id", "Total Tokens", "Total Cost"];
            await expect(
              popup.getByText(labels[0], { exact: true }),
            ).toBeVisible({ timeout: UI_READY });
            const all = popup.getByRole("checkbox", {
              name: "Toggle Select all",
              exact: true,
            });
            await all.check();
            await all.uncheck();
            for (const label of labels)
              await popup
                .getByText(label, { exact: true })
                .locator("..")
                .getByRole("checkbox")
                .check();
            await expect(
              popup.getByRole("checkbox", { checked: true }),
            ).toHaveCount(3, { timeout: UI_READY });
            await page.keyboard.press("Escape");
            await page.keyboard.press("Escape");
            await expect(
              page.getByText("View columns", { exact: true }),
            ).toBeHidden({ timeout: UI_READY });
            const cost = page.locator(
              `.clean-data-table:visible .ag-row[row-id="${rowId}"] [col-id="${costCol}"]`,
            );
            await expect(cost).toHaveText(costLabel, { timeout: UI_READY });
            await expect(
              page.locator(
                `.clean-data-table:visible .ag-row[row-id="${rowId}"] [col-id="${tokenCol}"]`,
              ),
            ).toHaveText(tokenLabel, { timeout: UI_READY });
            await cost.getByText(costLabel, { exact: true }).hover();
            const count: number = stage.count;
            const received = count
              ? `Counts only the ${count.toLocaleString()} model call${count === 1 ? "" : "s"} we received.`
              : "We haven't received any model calls.";
            await expect(page.getByRole("tooltip")).toHaveText(
              `${costValue}. ${received} The agent's own run summary isn't added, so the real total may be higher.`,
              { timeout: UI_READY },
            );
            await shot(page, testInfo, `capture-${stage.stage}-${costCol}`);
          }
        });
      }
    } finally {
      await checkBrowser();
    }
  },
);
