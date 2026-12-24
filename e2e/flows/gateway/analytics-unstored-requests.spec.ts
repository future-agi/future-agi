import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { expect, test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { POLL } from "../../lib/state-probe";

// The endpoint the gateway sends its request logs to, with its secret, as in
// request-log-tags.spec.ts (GatewayWebhookView). With log storage off the same
// delivery is counted and not stored.
const LOGS_WEBHOOK = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
const CONFIG = "/agentcc/gateways/default/config/";
const SAVE_MODE = "/usage/v2/retention/update/";
const KEYS = "/agentcc/api-keys/";
const ANALYTICS = "/agentcc/analytics/";
const ANALYTICS_ROUTE = "/dashboard/gateway/analytics";
const UI_READY = 60_000;
const REQUESTS = 4;
const ERRORS = 1;
const COST = 0.0125;

type Config = { result: { gateway_log_storage_mode: string } };
type Overview = { result: { total_requests: { value: number } } };
type Models = {
  result: {
    models: { model: string; request_count: number; stored_requests: number }[];
  };
};

test(
  "GW-E2E-089: With log storage off, every Analytics tab counts the requests that the header counts",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-089",
      area: "gateway",
      userGoal:
        "An admin who stores no request logs reads the same requests, cost and errors in every Analytics tab as in the header, and is told what is not known",
      steps: [
        "turn log storage off for the organization",
        "deliver four requests of one model, one of them failed, the way the gateway does",
        "open Analytics and read the model on Cost, Errors and Models, and the line on Latency",
      ],
      backendChecks: [
        "the model has four requests and none of them has a stored log",
        "the Cost, Latency, Errors and Models answers hold as many requests as the overview",
      ],
      browserChecks: [
        "Cost and Models show the four requests of the model, Errors shows its one error",
        "by status code, Errors says that the error has no stored log and where it is counted",
        "Latency says that some requests have no stored log",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(240_000);
    const mode = async () =>
      (await actor.api.get<Config>(CONFIG)).result.gateway_log_storage_mode;
    const setMode = (value: string) =>
      actor.api.post(SAVE_MODE, { gateway_log_storage_mode: value });
    const before = await mode();
    const name = `e2e-unstored-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const now = Date.now();
    const range = {
      start: new Date(now - 60 * 60_000).toISOString(),
      end: new Date(now + 10 * 60_000).toISOString(),
    };
    const read = <T>(path: string) =>
      actor.api.get<T>(`${ANALYTICS}${path}/`, range);
    const models = async () =>
      (await read<Models>("model-comparison")).result.models;
    const key = (
      await actor.api.post<{ result: { id: string; gateway_key_id: string } }>(
        KEYS,
        { name },
      )
    ).result;
    const gateway = await newBackendRequest();

    const open = async (tab: string, query: Record<string, string> = {}) => {
      const params = new URLSearchParams({ ...range, ...query });
      await page.goto(`${ANALYTICS_ROUTE}/${tab}?${params}`);
    };
    // The Model column is pinned, so a row is in two containers of the grid.
    const cell = (rowId: string, column: string) =>
      page.locator(`.ag-row[row-id="${rowId}"] [col-id="${column}"]`);

    try {
      await setMode("off");
      expect(await mode()).toBe("off");
      const delivered = await gateway.post(`${E2E.apiUrl}${LOGS_WEBHOOK}`, {
        headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
        data: {
          logs: Array.from({ length: REQUESTS }, (_, index) => ({
            request_id: `${name}-${index}`,
            auth_key_id: key.gateway_key_id,
            model: name,
            provider: "openai",
            status_code: index < ERRORS ? 500 : 200,
            is_error: index < ERRORS,
            latency_ms: 200,
            input_tokens: 10,
            output_tokens: 20,
            total_tokens: 30,
            cost: COST,
            timestamp: new Date(now).toISOString(),
            metadata: {
              org_id: actor.organizationId,
              cost_source: "provider_reported",
            },
          })),
        },
      });
      expect(delivered.status(), await delivered.text()).toBe(200);
      await expect
        .poll(async () => {
          const row = (await models()).find(({ model }) => model === name);
          return [row?.request_count, row?.stored_requests];
        }, POLL.ASYNC_JOB)
        .toEqual([REQUESTS, 0]);

      const requests = (await read<Overview>("overview")).result.total_requests
        .value;
      const sum = (rows: { request_count: number }[]) =>
        rows.reduce((total, row) => total + row.request_count, 0);
      expect(sum(await models())).toBe(requests);
      const cost = await read<{
        result: { breakdown: { request_count: number }[] };
      }>("cost-breakdown");
      expect(sum(cost.result.breakdown)).toBe(requests);
      const latency = await read<{
        result: { summary: { total_requests: number } };
      }>("latency-stats");
      expect(latency.result.summary.total_requests).toBe(requests);
      const errors = await read<{ result: { total_requests: number } }>(
        "error-breakdown",
      );
      expect(errors.result.total_requests).toBe(requests);

      await open("cost");
      await expect(cell(name, "request_count")).toHaveText(String(REQUESTS), {
        timeout: UI_READY,
      });
      await open("models");
      await expect(cell(`openai/${name}/`, "request_count")).toHaveText(
        String(REQUESTS),
        { timeout: UI_READY },
      );
      await expect(
        page.getByText("P95 latency is from requests with a stored log."),
      ).toBeVisible();
      await open("errors", { errors_group: "model" });
      await expect(cell(name, "error_count")).toHaveText(String(ERRORS), {
        timeout: UI_READY,
      });
      await open("errors");
      await expect(
        page.getByText(/errors? in this range (has|have) no stored log/),
      ).toBeVisible({ timeout: UI_READY });
      await open("latency");
      await expect(
        page.getByText(
          /only the average is known|requests? with a stored log, the average is from all/,
        ),
      ).toBeVisible({ timeout: UI_READY });
    } finally {
      // The organization is shared by every spec in the worker.
      if ((await mode()) !== before) await setMode(before);
      await actor.api.post(`${KEYS}${key.id}/revoke/`, {});
      await gateway.dispose();
    }
  },
);
