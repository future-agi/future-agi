import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { expect, test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { POLL } from "../../lib/state-probe";

// Pinned as in request-log-agent-context.spec.ts: the logs webhook the gateway
// flushes to (GatewayWebhookView), and the runs API the Runs pages call.
const LOGS_WEBHOOK_PATH = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
const RUNS_PATH = "/agentcc/agent-runs/";
const RUN_SUMMARY_PATH = "/agentcc/agent-runs/summary/";
const LOG_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;
// One page of request logs is 200 rows, so the busy run is longer than that.
const BUSY_CALLS = 230;
const BATCH = 100;
// The Runs page shows 50 runs at a time, so these fill one page and start a
// second.
const TEAM_RUNS = 53;
const PAGE = 50;

interface Run {
  run_id: string;
  agent_id: string;
  request_count: number;
  error_count: number;
}

test(
  "GW-E2E-083: a busy agent run does not hide the other runs, and an opened run counts all of its requests",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-083",
      area: "gateway",
      userGoal:
        "An engineer finds a quiet agent's run while another agent is busy, and reads how many requests each run made",
      steps: [
        `deliver ${BUSY_CALLS} logged requests of one run, then 2 older ones of another run`,
        "open Runs and see both runs with their request counts",
        "search for the quiet agent and see only its run",
        `page through the ${TEAM_RUNS} runs of a team while one of them goes on working, and see each run once`,
        "open the busy run by its id and read its summary",
        "stop the busy run, which has called no tool, on its page, and resume it",
      ],
      backendChecks: [
        "every request is stored in PG agentcc_request_log under the org",
        "the runs API lists both runs, newest first, with all of their requests counted",
        "a request that its caller stopped is counted as a request and not as an error",
        "the run guard says that the run is stopped, and after Resume that it is not",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);
    const req = await newBackendRequest();
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const busy = { runId: `e2e-busy-${suffix}`, agentId: `e2e-busy-agent-${suffix}` };
    const quiet = { runId: `e2e-quiet-${suffix}`, agentId: `e2e-quiet-agent-${suffix}` };
    const teamName = `e2e-team-${suffix}`;
    const team = Array.from({ length: TEAM_RUNS }, (_, i) => ({
      runId: `${teamName}-run-${String(i).padStart(2, "0")}`,
      agentId: teamName,
    }));
    await testInfo.attach("agent-runs-identity", {
      body: JSON.stringify({ organizationId: actor.organizationId, busy, quiet }),
      contentType: "application/json",
    });

    const created = await actor.api.post<{
      result: { gateway_key_id: string };
    }>("/agentcc/api-keys/", { name: `e2e-runs-${suffix}` });

    const now = Date.now();
    const entry = (
      run: typeof busy,
      index: number,
      ageMs: number,
      fields: Record<string, unknown> = {},
    ) => ({
      request_id: `${run.runId}-${index}`,
      auth_key_id: created.result.gateway_key_id,
      model: "gpt-4o-mini",
      provider: "openai",
      status_code: 200,
      latency_ms: 120,
      total_tokens: 42,
      cost: "0.000420",
      timestamp: new Date(now - ageMs).toISOString(),
      metadata: { org_id: actor.organizationId },
      agent: { agent_id: run.agentId, run_id: run.runId, step: "plan" },
      ...fields,
    });
    const logs = [
      ...Array.from({ length: BUSY_CALLS }, (_, i) =>
        entry(busy, i, 60_000 + i * 100),
      ),
      // 499: the caller closed the connection.
      entry(quiet, 0, 600_000, { status_code: 499, is_error: true }),
      entry(quiet, 1, 601_000),
    ];

    const store = async (entries: ReturnType<typeof entry>[]) => {
      for (let start = 0; start < entries.length; start += BATCH) {
        const res = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
          headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
          data: { logs: entries.slice(start, start + BATCH) },
        });
        expect(res.status(), await res.text()).toBe(200);
      }
      await expect
        .poll(async () => {
          const [stored] = await probe.pg<{ n: string }>(
            "SELECT count(*) AS n FROM agentcc_request_log WHERE organization_id = $1 AND request_id = ANY($2)",
            [actor.organizationId, entries.map((log) => log.request_id)],
          );
          return Number(stored.n);
        }, LOG_VISIBLE)
        .toBe(entries.length);
    };

    await test.step("Storage: every request is stored", () => store(logs));

    await test.step("API: both runs are listed with all of their requests", async () => {
      const listed = await actor.api.get<{ results: Run[] }>(RUNS_PATH, {
        search: suffix,
      });
      expect(
        listed.results.map((run) => [
          run.run_id,
          run.agent_id,
          run.request_count,
          run.error_count,
        ]),
      ).toEqual([
        [busy.runId, busy.agentId, BUSY_CALLS, 0],
        [quiet.runId, quiet.agentId, 2, 0],
      ]);
    });

    const row = (text: string) =>
      page.locator(".ag-center-cols-container .ag-row").filter({ hasText: text });

    await test.step("UI: Runs lists both, and search finds the quiet one", async () => {
      await page.goto("/dashboard/gateway/runs", {
        waitUntil: "domcontentloaded",
      });
      await expect(row(busy.agentId).locator('[col-id="requests"]')).toHaveText(
        String(BUSY_CALLS),
        { timeout: UI_READY },
      );
      await expect(
        row(quiet.agentId).locator('[col-id="requests"]'),
      ).toHaveText("2");
      await page
        .getByLabel("Search by run, agent, step or model")
        .fill(quiet.agentId);
      await expect(row(busy.agentId)).toHaveCount(0, { timeout: UI_READY });
      await expect(row(quiet.agentId)).toHaveCount(1);
    });

    await test.step("UI: paging shows each run once while one goes on working", async () => {
      await store(team.map((run, i) => entry(run, 0, 1_000_000 + i * 1000)));
      const answered = async (pageNumber: number) => {
        const response = await page.waitForResponse((res) => {
          const { pathname, searchParams } = new URL(res.url());
          return (
            pathname.endsWith(RUNS_PATH) &&
            searchParams.get("search") === teamName &&
            searchParams.get("page") === String(pageNumber)
          );
        });
        const { results } = (await response.json()) as { results: Run[] };
        return results.map((run) => run.run_id);
      };
      const first = answered(1);
      await page
        .getByLabel("Search by run, agent, step or model")
        .fill(teamName);
      const shown = await first;
      expect(shown).toHaveLength(PAGE);

      // The run at the end of page 2 makes the newest request of all.
      await store([entry(team[TEAM_RUNS - 1], 1, 0)]);
      const second = answered(2);
      await page.getByRole("button", { name: /next page/i }).click();
      expect([...shown, ...(await second)]).toEqual(
        team.map((run) => run.runId),
      );
      await expect(row(teamName)).toHaveCount(TEAM_RUNS - PAGE);
      await expect(
        page.getByText(`${TEAM_RUNS} matching runs in the last 7 days, as of`),
      ).toBeVisible();
    });

    await test.step("UI: the opened run counts all of its requests", async () => {
      await page.getByLabel("Open a run by id").fill(busy.runId);
      await page.getByRole("button", { name: "Open", exact: true }).click();
      const summary = page.getByRole("group", { name: "Summary" });
      await expect(summary).toContainText(`Requests${BUSY_CALLS}`, {
        timeout: UI_READY,
      });
      const { result } = await actor.api.get<{ result: Run }>(RUN_SUMMARY_PATH, {
        run_id: busy.runId,
      });
      expect(result).toMatchObject({
        run_id: busy.runId,
        request_count: BUSY_CALLS,
        error_count: 0,
      });
    });

    await test.step("UI: a run that has called only models is stopped and resumed", async () => {
      const guardPath = `/agentcc/mcp/runs/${encodeURIComponent(busy.runId)}/guard/`;
      const stopped = async () =>
        (await actor.api.get<{ stopped: boolean }>(guardPath)).stopped;
      const guard = page.getByRole("region", { name: "Run guard" });
      await expect(guard.getByText("Running", { exact: true })).toBeVisible({
        timeout: UI_READY,
      });
      await guard.getByRole("button", { name: "Stop run" }).click();
      await page
        .getByRole("dialog")
        .getByRole("button", { name: "Stop run" })
        .click();
      await expect(guard.getByText("Stopped", { exact: true })).toBeVisible();
      expect(await stopped()).toBe(true);
      await guard.getByRole("button", { name: "Resume run" }).click();
      await expect(guard.getByText("Running", { exact: true })).toBeVisible();
      expect(await stopped()).toBe(false);
    });

    await req.dispose();
  },
);
