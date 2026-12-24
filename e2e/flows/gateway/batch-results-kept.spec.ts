import { request } from "@playwright/test";
import { test, expect } from "../../lib/fixtures";
import { E2E } from "../../lib/env";
import { POLL } from "../../lib/state-probe";
import { flowAnnotation } from "../../lib/flow-meta";

// agentcc/urls.py (AgentccAPIKeyViewSet) and the gateway's own batch routes.
const KEYS = "/agentcc/api-keys/";
const BATCHES = "/v1/batches";
// GatewaySettingsSection.jsx: the Batch jobs tab, and one job opened by its address.
const BATCH_TAB = "/dashboard/gateway/settings?tab=batch-jobs";
const UI_READY = 60_000;

type Batch = { batch_id: string; status: string; expires_at?: string };

test(
  "GW-E2E-088: An ended batch job says until when its results can be read",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-088",
      area: "gateway",
      userGoal:
        "A gateway admin opens a finished batch job and knows how long there is time to fetch its results",
      steps: [
        "create a gateway key and send a batch of one request with it",
        "wait until the batch has ended",
        "open the batch job by its address in Gateway settings > Batch jobs",
      ],
      backendChecks: [
        "the gateway gives the ended batch a time until which it is kept",
        "the batch answer of the platform API holds the same time",
      ],
      browserChecks: [
        "the job window says until when the results can be read, with that time",
        "it says that the batch failed because every request in it failed",
        "the Batch API card says where batches are kept and for how long",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(240_000);
    const name = `e2e-batch-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const key = (
      await actor.api.post<{ result: { id: string; key: string } }>(KEYS, {
        name,
      })
    ).result;
    const gateway = await request.newContext({
      baseURL: E2E.gatewayUrl,
      timeout: 30_000,
      extraHTTPHeaders: { Authorization: `Bearer ${key.key}` },
    });
    try {
      // No provider is needed: a batch whose requests all fail ends as well.
      const submitted = await gateway.post(BATCHES, {
        data: {
          requests: [
            {
              model: `${name}-model`,
              messages: [{ role: "user", content: "hello" }],
            },
          ],
        },
      });
      expect(submitted.ok(), await submitted.text()).toBe(true);
      const id = ((await submitted.json()) as Batch).batch_id;
      let ended: Batch | undefined;
      await expect
        .poll(async () => {
          ended = (await (
            await gateway.get(`${BATCHES}/${id}`)
          ).json()) as Batch;
          return ended.status;
        }, POLL.ASYNC_JOB)
        .toBe("failed");
      const until = Date.parse(ended?.expires_at ?? "");
      expect(until).toBeGreaterThan(Date.now());

      const read = await actor.api.get<{ result: Batch }>(
        "/agentcc/gateways/default/get-batch/",
        { batch_id: id },
      );
      expect(Date.parse(read.result.expires_at ?? "")).toBe(until);

      await page.goto(`${BATCH_TAB}&batch_id=${id}`);
      const job = page.getByRole("dialog", { name: /Batch details/ });
      const line = job.getByText(/^Results can be read until/);
      await expect(line).toBeVisible({ timeout: UI_READY });
      await expect(
        job.getByText(
          "Batch failed. Every request in it failed. The results below say why.",
        ),
      ).toBeVisible();
      expect(
        Date.parse((await line.locator("time").getAttribute("datetime")) ?? ""),
      ).toBe(until);

      await job.getByRole("button", { name: "Close", exact: true }).click();
      await expect(
        page.getByText(
          /^(In this gateway node's memory|On this gateway's disk|In Redis): /,
        ),
      ).toBeVisible();
      await expect(
        page.getByText(
          /^At least \d+ (minutes?|hours?|days) after a batch ends$/,
        ),
      ).toBeVisible();
    } finally {
      await gateway.dispose();
      await actor.api.post(`${KEYS}${key.id}/revoke/`, {});
    }
  },
);
