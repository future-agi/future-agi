import { readFile } from "node:fs/promises";

import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";
import { expect, signInThroughPage, test } from "../../lib/page-sign-in";
import { POLL } from "../../lib/state-probe";

// Pinned as in request-log-tags.spec.ts: the logs webhook the gateway flushes
// to (FormatLogsWebhookURL in agentcc-gateway/internal/plugins/logging/flusher.go,
// GatewayWebhookView) and the list endpoint the Logs table calls. The entries
// below carry the log-entry-v2 and outcome-event-v1 fields that flusher emits.
const LOGS_WEBHOOK_PATH = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
const REQUEST_LOGS_PATH = "/agentcc/request-logs/";
// The opt-in Agent & billing columns (logs/columns/gatewayColumns.js).
const ROWS = ".ag-center-cols-container .ag-row";
const STEP_CELL = `${ROWS} [col-id="gateway:agentStep"]`;
const ATTEMPTS_CELL = `${ROWS} [col-id="gateway:attemptCount"]`;
const LOG_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;

interface Paginated<T> {
  count: number;
  results: T[];
}
interface RequestLogRow {
  request_id: string;
  agent_run_id: string | null;
  agent_step: string | null;
  attempt_count: number;
}

test(
  "GW-E2E-056: a gateway request shows the agent step and run it was made in",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-056",
      area: "gateway",
      userGoal:
        "An engineer finds the gateway requests one agent step made and reads the agent context of a request",
      steps: [
        "mint a gateway API key and deliver one logs webhook batch: two requests with agent fields, one without, and an outcome event",
        "sign in through the sign-in page",
        "open AI Gateway from the product switcher, then Logs",
        "show the Step and Attempts columns with the Columns picker",
        "pick the plan step in the Filters panel and apply it",
        "open the request left in the table and read its Agent section",
        "close it and export the filtered table as CSV",
      ],
      backendChecks: [
        "each request's agent, attempt and generation fields are stored in PG agentcc_request_log under the org",
        "the outcome event is stored once in PG agentcc_request_outcome under the org it names, though the batch is delivered twice, and is not a request log",
        "the list endpoint filters by run_id, and by step from a start time",
        "the request without agent fields shows a dash in both columns",
        "the CSV holds the one filtered request with its agent, step, run and API key name",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Ingestion poll, sign-in, navigation and about ten UI_READY-budgeted waits.
    test.setTimeout(780_000);
    const req = await newBackendRequest();
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const runId = `e2e-run-${suffix}`;
    const workflow = `e2e-workflow-${suffix}`;
    const planned = `e2e-agent-${suffix}-plan`;
    const acted = `e2e-agent-${suffix}-act`;
    const plain = `e2e-agent-${suffix}-plain`;
    const generationId = `gen-${suffix}`;
    const eventId = `evt-${suffix}`;
    const keyName = `e2e-agent-${suffix}`;
    await testInfo.attach("agent-context-identity", {
      body: JSON.stringify({
        organizationId: actor.organizationId,
        runId,
        requests: [planned, acted, plain],
        eventId,
      }),
      contentType: "application/json",
    });

    const created = await actor.api.post<{
      result: { gateway_key_id: string };
    }>("/agentcc/api-keys/", { name: keyName });

    const now = Date.now();
    const entry = (requestId: string, ageMs: number, fields = {}) => ({
      request_id: requestId,
      auth_key_id: created.result.gateway_key_id,
      model: "gpt-4o-mini",
      provider: "openai",
      status_code: 200,
      latency_ms: 120,
      total_tokens: 42,
      cost: "0.000420",
      timestamp: new Date(now - ageMs).toISOString(),
      metadata: { org_id: actor.organizationId, auth_key_name: keyName },
      ...fields,
    });
    const agent = (step: string) => ({
      framework: "langgraph",
      agent_id: "e2e-support-bot",
      run_id: runId,
      workflow,
      step,
      env: "staging",
    });
    const batch = {
      logs: [
        entry(planned, 0, {
          generation_id: generationId,
          attempt_count: 2,
          agent: agent("plan"),
        }),
        entry(acted, 1_000, {
          generation_id: `${generationId}-act`,
          attempt_count: 1,
          agent: agent("act"),
        }),
        entry(plain, 2_000),
        {
          kind: "outcome",
          event_id: eventId,
          org_id: actor.organizationId,
          generation_id: generationId,
          outcome: "bad",
          source: "feedback",
          agent_run_id: runId,
          ts_ms: now,
        },
      ],
    };
    // The gateway resends a batch it got no answer for, so deliver it twice.
    for (let delivery = 0; delivery < 2; delivery += 1) {
      const res = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
        headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
        data: batch,
      });
      expect(res.status(), await res.text()).toBe(200);
    }

    const listFor = (params: Record<string, string>) =>
      actor.api.get<Paginated<RequestLogRow>>(REQUEST_LOGS_PATH, params);

    await test.step("Storage: the agent fields and the outcome event are stored", async () => {
      await expect
        .poll(async () => (await listFor({ run_id: runId })).count, LOG_VISIBLE)
        .toBe(2);
      const stored = await probe.pg<{
        request_id: string;
        agent_step: string | null;
        agent_run_id: string | null;
        attempt_count: number;
        generation_id: string | null;
      }>(
        "SELECT request_id, agent_step, agent_run_id, attempt_count, generation_id FROM agentcc_request_log WHERE organization_id = $1 ORDER BY started_at DESC",
        [actor.organizationId],
      );
      expect(stored).toEqual([
        {
          request_id: planned,
          agent_step: "plan",
          agent_run_id: runId,
          attempt_count: 2,
          generation_id: generationId,
        },
        {
          request_id: acted,
          agent_step: "act",
          agent_run_id: runId,
          attempt_count: 1,
          generation_id: `${generationId}-act`,
        },
        {
          request_id: plain,
          agent_step: null,
          agent_run_id: null,
          attempt_count: 1,
          generation_id: null,
        },
      ]);
      const outcomes = await probe.pg<{
        event_id: string;
        request_id: string;
        outcome: string;
      }>(
        "SELECT event_id, request_id, outcome FROM agentcc_request_outcome WHERE organization_id = $1",
        [actor.organizationId],
      );
      expect(outcomes).toEqual([
        { event_id: eventId, request_id: generationId, outcome: "bad" },
      ]);
    });

    await test.step("UI: open Logs and show the Step and Attempts columns", async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await page
        .getByTestId("omega-product-switcher")
        .click({ timeout: UI_READY });
      await page
        .getByRole("menuitem", { name: /AI Gateway/i })
        .click({ timeout: UI_READY });
      await page
        .getByRole("navigation", { name: "AI Gateway" })
        .getByRole("link", { name: "Logs", exact: true })
        .click({ timeout: UI_READY });
      await expect(page.locator(ROWS)).toHaveCount(3, { timeout: UI_READY });

      await page.getByRole("button", { name: "Columns" }).click();
      const picker = page.getByRole("dialog", { name: "Choose columns" });
      for (const column of ["Step", "Attempts"]) {
        await picker.getByRole("checkbox", { name: column, exact: true }).check();
      }
      await page.keyboard.press("Escape");
      await expect(page.locator(STEP_CELL)).toHaveText(["plan", "act", "—"], {
        timeout: UI_READY,
      });
      await expect(page.locator(ATTEMPTS_CELL)).toHaveText(["2", "1", "—"], {
        timeout: UI_READY,
      });
    });

    await test.step("UI: filter to the plan step", async () => {
      await page.getByRole("button", { name: "Filters", exact: true }).click();
      const drawer = page.locator(".MuiDrawer-paper").filter({
        has: page.getByRole("button", { name: "Close filters" }),
      });
      await drawer.getByRole("combobox", { name: "Step", exact: true }).click();
      await page.getByRole("option", { name: "plan", exact: true }).click();
      // The option list stays open after a pick; Escape closes only the list.
      await page.keyboard.press("Escape");
      await drawer.getByRole("button", { name: "Apply", exact: true }).click();
      await expect(page.locator(STEP_CELL)).toHaveText(["plan"], {
        timeout: UI_READY,
      });
    });

    await test.step("UI: the request's Agent section names its workflow and step", async () => {
      await page.locator(STEP_CELL).click();
      const agentSection = page
        .getByRole("dialog")
        .locator("section")
        .filter({
          has: page.getByRole("heading", { name: "Agent", exact: true }),
        });
      await expect(agentSection).toContainText("langgraph", {
        timeout: UI_READY,
      });
      await expect(agentSection).toContainText(workflow);
      await expect(agentSection).toContainText("staging");
      await expect(
        agentSection.getByRole("link", { name: "Open run" }),
      ).toHaveAttribute("href", new RegExp(runId));
    });

    await test.step("UI: the CSV export holds the agent, step, run and key name", async () => {
      await page.keyboard.press("Escape");
      await page.getByRole("button", { name: "Export", exact: true }).click();
      await page.getByRole("menuitem", { name: "Export CSV" }).click();
      const dialog = page.getByRole("dialog", { name: "Export CSV" });
      await expect(dialog).toContainText("1 request will be exported.", {
        timeout: UI_READY,
      });
      const [download] = await Promise.all([
        page.waitForEvent("download", { timeout: UI_READY }),
        dialog.getByRole("button", { name: "Download" }).click(),
      ]);
      const [header, ...rows] = (await readFile(await download.path(), "utf8"))
        .trim()
        .split(/\r?\n/)
        .map((line) => line.split(","));
      expect(rows).toHaveLength(1);
      const cell = (column: string) => rows[0][header.indexOf(column)];
      expect({
        request_id: cell("request_id"),
        agent_id: cell("agent_id"),
        agent_step: cell("agent_step"),
        agent_run_id: cell("agent_run_id"),
        api_key_name: cell("api_key_name"),
      }).toEqual({
        request_id: planned,
        agent_id: "e2e-support-bot",
        agent_step: "plan",
        agent_run_id: runId,
        api_key_name: keyName,
      });
    });

    await test.step("API: the step filter returns the row the table shows", async () => {
      // A step alone could name most of the history, so the list asks for a
      // start time with it (_apply_fact_filters in agentcc/views/request_log.py).
      const filtered = await listFor({
        step: "plan",
        started_after: new Date(now - 60_000).toISOString(),
      });
      expect(filtered.results.map((row) => row.request_id)).toEqual([planned]);
      expect(filtered.results[0]).toMatchObject({
        agent_run_id: runId,
        agent_step: "plan",
        attempt_count: 2,
      });
    });

    await req.dispose();
  },
);
