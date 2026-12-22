import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";
import { expect, signInThroughPage, test } from "../../lib/page-sign-in";
import { POLL } from "../../lib/state-probe";

// The logs webhook the gateway flushes to and its secret, pinned as in
// request-log-tags.spec.ts (FormatLogsWebhookURL in
// agentcc-gateway/internal/plugins/logging/flusher.go, GatewayWebhookView).
const LOGS_WEBHOOK_PATH = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
// The org's Gateway log storage mode on a self-hosted install
// (ee/usage/urls.py "retention-policy/", RetentionPolicyView.get and .patch;
// body field from RetentionPolicyUpdateRequestSerializer).
const RETENTION_PATH = "/usage/retention-policy/";
// The endpoints the Cost, Errors and Models tabs call
// (frontend/src/sections/gateway/analytics/hooks/useAnalytics*.js).
const ANALYTICS = "/agentcc/analytics/";
// AG Grid rows and cells of GatewayGrid; col-id is the column's field
// (CostAnalytics.jsx groupColumns, ErrorAnalytics.jsx TOP_ERROR_COLUMNS,
// ModelComparison.jsx columns).
const ROWS = ".ag-center-cols-container .ag-row";
// ErrorAnalytics.jsx NO_CATEGORY: errors stored without a category.
const NO_CATEGORY = "No category";
// analyticsRange.js DEFAULT_RANGE: the page opens on the last 24 hours.
const DEFAULT_RANGE_MS = 24 * 60 * 60 * 1000;
const BUCKET_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;
const REQUESTS = 4;
const ERRORS = 2;
// A provider-reported cost is kept as sent (log_ingestion._compute_cost).
const COST_PER_REQUEST = 0.0125;

interface Envelope<T> {
  result: T;
}
interface RetentionSummary {
  gateway_log_storage_mode: string;
}
interface CostRow {
  name: string;
  request_count: number;
  total_cost: string | null;
}
interface ErrorRow {
  name: string;
  error_count: number;
}
interface ErrorBreakdown {
  group_by: string;
  total_errors: number;
  breakdown: ErrorRow[];
}
interface ModelRow {
  model: string;
  provider: string;
  request_count: number;
  error_count: number;
  p95_latency_ms: number | null;
}

test(
  "GW-E2E-059: with log storage off, the Cost, Errors and Models tabs count the requests the gateway counted",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-059",
      area: "gateway",
      userGoal:
        "A platform engineer with Gateway log storage off sees the requests the gateway counted in the Cost, Errors and Models tabs, and can group Errors by category",
      steps: [
        "turn Gateway log storage off for the org",
        "mint a gateway API key and deliver four requests of one model on the logs webhook, two of them failing",
        "sign in through the sign-in page",
        "open AI Gateway from the product switcher, then Analytics",
        "read the model's row on the Cost tab",
        "on the Errors tab, group by Model and read the model's row, then group by Category",
        "read the model's row on the Models tab",
      ],
      backendChecks: [
        "no request is stored in PG agentcc_request_log, and PG agentcc_request_metric_bucket counts the four requests, two errors and their cost for the model",
        "cost-breakdown, error-breakdown and model-comparison return the model with its four requests, two errors and cost, and model-comparison gives it no P95 latency since none was stored",
        "error-breakdown grouped by error_category answers 200 with that grouping and counts the two errors as uncategorised; an unsupported group_by answers 400",
        "the Cost, Errors and Models rows of the model show the counts the API returns",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Bucket poll (60 s), sign-in and navigation, and about eight UI_READY
    // waits that each settle well under their 60 s ceiling.
    test.setTimeout(300_000);
    const req = await newBackendRequest();
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const model = `e2e-analytics-model-${suffix}`;
    const requestIds = Array.from(
      { length: REQUESTS },
      (_, index) => `e2e-analytics-${suffix}-${index}`,
    );
    const range = {
      start: new Date(Date.now() - DEFAULT_RANGE_MS).toISOString(),
      end: new Date(Date.now() + 10 * 60 * 1000).toISOString(),
    };
    const analytics = <T>(path: string, params: Record<string, string> = {}) =>
      actor.api.get<Envelope<T>>(`${ANALYTICS}${path}/`, {
        ...range,
        ...params,
      });
    const uncategorised = async () =>
      (
        await analytics<ErrorBreakdown>("error-breakdown", {
          group_by: "error_category",
          top_n: "50",
        })
      ).result.breakdown.find((row) => row.name === "unknown")?.error_count ??
      0;

    const before =
      await actor.api.get<Envelope<RetentionSummary>>(RETENTION_PATH);
    const previousMode = before.result.gateway_log_storage_mode;
    expect(typeof previousMode).toBe("string");
    const uncategorisedBefore = await uncategorised();
    await testInfo.attach("analytics-unstored-identity", {
      body: JSON.stringify({
        organizationId: actor.organizationId,
        model,
        requestIds,
        previousMode,
        uncategorisedBefore,
        range,
      }),
      contentType: "application/json",
    });

    try {
      await actor.api.patch(RETENTION_PATH, {
        gateway_log_storage_mode: "off",
      });

      const created = await actor.api.post<{
        result: { gateway_key_id: string };
      }>("/agentcc/api-keys/", { name: `e2e-analytics-${suffix}` });
      const now = Date.now();
      const logs = requestIds.map((requestId, index) => {
        const failed = index < ERRORS;
        return {
          request_id: requestId,
          auth_key_id: created.result.gateway_key_id,
          model,
          provider: "openai",
          status_code: failed ? 500 : 200,
          is_error: failed,
          error_message: failed ? "upstream failed" : "",
          latency_ms: 200,
          input_tokens: 10,
          output_tokens: 20,
          total_tokens: 30,
          cost: COST_PER_REQUEST,
          timestamp: new Date(now - index * 1_000).toISOString(),
          metadata: {
            org_id: actor.organizationId,
            cost_source: "provider_reported",
          },
        };
      });
      const delivered = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
        headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
        data: { logs },
      });
      expect(delivered.status(), await delivered.text()).toBe(200);

      await test.step("Storage: no log row, the requests are in the counters", async () => {
        await expect
          .poll(
            async () =>
              (
                await probe.pg<{ requests: number | null }>(
                  "SELECT SUM(request_count)::int AS requests FROM agentcc_request_metric_bucket WHERE organization_id = $1 AND model = $2",
                  [actor.organizationId, model],
                )
              )[0]?.requests ?? 0,
            BUCKET_VISIBLE,
          )
          .toBe(REQUESTS);
        const counters = await probe.pg<{
          errors: number;
          cost: string;
        }>(
          "SELECT SUM(error_count)::int AS errors, SUM(cost)::text AS cost FROM agentcc_request_metric_bucket WHERE organization_id = $1 AND model = $2",
          [actor.organizationId, model],
        );
        expect(counters[0].errors).toBe(ERRORS);
        expect(Number(counters[0].cost)).toBeCloseTo(
          REQUESTS * COST_PER_REQUEST,
          6,
        );
        const stored = await probe.pg<{ rows: number }>(
          "SELECT COUNT(*)::int AS rows FROM agentcc_request_log WHERE organization_id = $1 AND request_id = ANY($2)",
          [actor.organizationId, requestIds],
        );
        expect(stored[0].rows).toBe(0);
      });

      const uncategorisedAfter = uncategorisedBefore + ERRORS;

      await test.step("API: the tabs' endpoints count the model's requests", async () => {
        const cost = await analytics<{ breakdown: CostRow[] }>(
          "cost-breakdown",
          { group_by: "model", top_n: "50" },
        );
        const costRow = cost.result.breakdown.find((row) => row.name === model);
        expect(costRow?.request_count).toBe(REQUESTS);
        expect(Number(costRow?.total_cost)).toBeCloseTo(
          REQUESTS * COST_PER_REQUEST,
          6,
        );

        const errors = await analytics<ErrorBreakdown>("error-breakdown", {
          group_by: "model",
          top_n: "50",
        });
        expect(
          errors.result.breakdown.find((row) => row.name === model)
            ?.error_count,
        ).toBe(ERRORS);

        const models = await analytics<{ models: ModelRow[] }>(
          "model-comparison",
        );
        expect(
          models.result.models.find((row) => row.model === model),
        ).toMatchObject({
          provider: "openai",
          request_count: REQUESTS,
          error_count: ERRORS,
          p95_latency_ms: null,
        });
      });

      await test.step("API: errors group by category, an unknown grouping is refused", async () => {
        const byCategory = await analytics<ErrorBreakdown>("error-breakdown", {
          group_by: "error_category",
          top_n: "50",
        });
        expect(byCategory.result.group_by).toBe("error_category");
        expect(
          byCategory.result.breakdown.find((row) => row.name === "unknown")
            ?.error_count,
        ).toBe(uncategorisedAfter);

        const refused = await actor.api.request<{ result?: string }>(
          "get",
          `${ANALYTICS}error-breakdown/`,
          { params: { ...range, group_by: "e2e-not-a-grouping" } },
        );
        expect(refused.status).toBe(400);
        expect(JSON.stringify(refused.body)).toContain(
          "group_by must be one of",
        );
      });

      const rowOf = (name: string) =>
        page.locator(ROWS).filter({ hasText: name });

      await test.step("UI: the Cost tab shows the model's requests and cost", async () => {
        await signInThroughPage(page, actor, { timeout: UI_READY });
        await page
          .getByTestId("omega-product-switcher")
          .click({ timeout: UI_READY });
        await page
          .getByRole("menuitem", { name: /AI Gateway/i })
          .click({ timeout: UI_READY });
        await page
          .getByRole("navigation", { name: "AI Gateway" })
          .getByRole("link", { name: "Analytics", exact: true })
          .click({ timeout: UI_READY });
        await page
          .getByRole("tablist", { name: "Analytics views" })
          .getByRole("tab", { name: "Cost", exact: true })
          .click({ timeout: UI_READY });
        const costRow = rowOf(model);
        await expect(costRow.locator('[col-id="request_count"]')).toHaveText(
          String(REQUESTS),
          { timeout: UI_READY },
        );
        await expect(costRow.locator('[col-id="total_cost"]')).toHaveText(
          /^\$0\.050*$/,
          { timeout: UI_READY },
        );
      });

      await test.step("UI: the Errors tab counts the model's errors and groups by category", async () => {
        await page
          .getByRole("tablist", { name: "Analytics views" })
          .getByRole("tab", { name: "Errors", exact: true })
          .click();
        const groupBy = page.getByRole("group", { name: "Group by" });
        await groupBy
          .getByRole("button", { name: "Model", exact: true })
          .click({ timeout: UI_READY });
        await expect(rowOf(model).locator('[col-id="error_count"]')).toHaveText(
          String(ERRORS),
          { timeout: UI_READY },
        );

        await groupBy
          .getByRole("button", { name: "Category", exact: true })
          .click();
        await expect(
          rowOf(NO_CATEGORY).locator('[col-id="error_count"]'),
        ).toHaveText(uncategorisedAfter.toLocaleString("en-US"), {
          timeout: UI_READY,
        });
        await expect(rowOf(model)).toHaveCount(0, { timeout: UI_READY });
      });

      await test.step("UI: the Models tab shows the model's requests", async () => {
        await page
          .getByRole("tablist", { name: "Analytics views" })
          .getByRole("tab", { name: "Models", exact: true })
          .click();
        await expect(
          rowOf(model).locator('[col-id="request_count"]'),
        ).toHaveText(String(REQUESTS), { timeout: UI_READY });
      });
    } finally {
      await actor.api.patch(RETENTION_PATH, {
        gateway_log_storage_mode: previousMode,
      });
      await req.dispose();
    }
  },
);
