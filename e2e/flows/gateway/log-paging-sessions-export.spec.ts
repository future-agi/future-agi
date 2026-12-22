import type { Page, Response } from "@playwright/test";
import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";
import { expect, signInThroughPage, test } from "../../lib/page-sign-in";
import { POLL } from "../../lib/state-probe";

const LOGS_WEBHOOK_PATH = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
const REQUEST_LOGS_PATH = "/agentcc/request-logs/";
const EXPORT_PATH = "/agentcc/request-logs/export/";
const SESSIONS_PATH = "/agentcc/sessions/";
const ROWS = ".ag-center-cols-container .ag-row";
const MODEL_CELL = `${ROWS} [col-id="builtin:model"]`;
const STATUS_HEADER = '.ag-header-cell[col-id="builtin:statusCode"]';
const IDLE_TIMEOUT_SECONDS = 30 * 60;
const IDLE_DETAIL =
  "No request for 30 minutes. A new request with this session id opens it again.";
const TIED_ROWS = 25;
const API_PAGE_SIZE = 4;
const UI_PAGE_SIZE = 10;
const EXPORT_ROWS = 3;
const LOG_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;

interface Paginated<T> {
  count: number;
  results: T[];
}
interface LogRow {
  id: string;
  request_id: string;
  model: string;
  status_code: number;
}
interface SessionRow {
  id: string;
  session_id: string;
  status: string;
  closed_reason: string;
  idle_timeout_seconds: number;
  first_request_at: string | null;
  last_request_at: string | null;
}

const isoOf = (value: string | null) =>
  value ? new Date(value).toISOString() : null;

function listResponse(
  page: Page,
  path: string,
  params: Record<string, string>,
  absent: string[] = [],
): Promise<Response> {
  return page.waitForResponse(
    (r) => {
      const url = new URL(r.url());
      if (url.pathname !== path || r.request().method() !== "GET" || !r.ok())
        return false;
      if (url.searchParams.get("limit") === "1") return false;
      if (absent.some((key) => url.searchParams.has(key))) return false;
      return Object.entries(params).every(
        ([key, value]) => url.searchParams.get(key) === value,
      );
    },
    { timeout: UI_READY },
  );
}

async function resultsOf<T>(response: Response): Promise<T[]> {
  const body = (await response.json()) as {
    results?: T[];
    result?: { results?: T[] };
  };
  return body.result?.results ?? body.results ?? [];
}

test(
  "GW-E2E-061: sorted log pages hold every request once, idle sessions read closed and a capped export streams its first rows",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-061",
      area: "gateway",
      userGoal:
        "An engineer pages through gateway Logs sorted by status without a request repeating or going missing, sees which gateway sessions have gone idle and when each last saw a request, and exports the first rows of a large match",
      steps: [
        "mint a gateway API key and deliver one logs webhook batch: 25 requests of one application with the same status code and start time, one request in a session two hours ago and one in a session now",
        "sign in through the sign-in page",
        "open AI Gateway from the product switcher, then Logs",
        "pick the application in the Filters panel and apply it",
        "set Rows per page to 10 and sort by the Status column",
        "read the Model cells of each page, going to the next page until the last",
        "open Sessions and search for the two seeded sessions",
        "read each session's Status and Last request",
        "pick Closed, then Active, in the Status filter",
      ],
      backendChecks: [
        "PG agentcc_request_log holds the 25 tied requests under the org with one status code and one start time, and PG agentcc_session holds both sessions stored as active",
        "the list endpoint, paged 4 at a time with ordering status_code and with ordering -status_code, returns each tied request exactly once, in the order status code, then newest start, then id",
        "each Logs page shows exactly the rows its list response returned, and the three pages together show each tied request once, in the API's order",
        "the sessions endpoint reports the idle session closed with closed_reason idle and the live one active, both with first and last request times equal to their request's start and a 30 minute idle timeout",
        "status=closed returns only the idle session and status=active only the live one",
        "Sessions shows the idle session Closed with its idle reason and the live one Active, each with its Last request time, and the Status filter keeps only the matching session",
        "the export with max_rows 3 of 25 matching requests answers 200 with exactly the first 3 requests in the list order, one above the match count returns all 25, and max_rows 0 is refused",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(900_000);
    page.setDefaultTimeout(UI_READY);
    const req = await newBackendRequest();
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const application = `e2e-gw58-app-${suffix}`;
    const sessionPrefix = `e2e-gw58-${suffix}`;
    const idleSession = `${sessionPrefix}-idle`;
    const liveSession = `${sessionPrefix}-live`;
    const now = Date.now();
    const tiedAt = new Date(now - 60_000).toISOString();
    const idleAt = new Date(now - 2 * 60 * 60_000).toISOString();
    const liveAt = new Date(now).toISOString();
    const tied = Array.from({ length: TIED_ROWS }, (_, index) => {
      const n = String(index).padStart(2, "0");
      return {
        requestId: `e2e-gw58-${suffix}-${n}`,
        model: `e2e-gw58-model-${suffix}-${n}`,
      };
    });
    const tiedIds = tied.map((row) => row.requestId);
    const modelOf = new Map(tied.map((row) => [row.requestId, row.model]));

    try {
      const created = await actor.api.post<{
        result: { id: string; gateway_key_id: string };
      }>("/agentcc/api-keys/", { name: `e2e-gw58-${suffix}` });
      const gatewayKeyId = created.result.gateway_key_id;

      const entry = (
        requestId: string,
        model: string,
        timestamp: string,
        extra: { application?: string; session_id?: string } = {},
      ) => ({
        request_id: requestId,
        auth_key_id: gatewayKeyId,
        model,
        provider: "openai",
        status_code: 200,
        latency_ms: 120,
        total_tokens: 42,
        cost: "0.000420",
        timestamp,
        ...(extra.session_id ? { session_id: extra.session_id } : {}),
        metadata: {
          org_id: actor.organizationId,
          ...(extra.application ? { application: extra.application } : {}),
        },
      });
      const batch = {
        logs: [
          ...tied.map((row) =>
            entry(row.requestId, row.model, tiedAt, { application }),
          ),
          entry(`${idleSession}-req`, "gpt-4o-mini", idleAt, {
            session_id: idleSession,
          }),
          entry(`${liveSession}-req`, "gpt-4o-mini", liveAt, {
            session_id: liveSession,
          }),
        ],
      };
      await testInfo.attach("seeded-ids", {
        contentType: "application/json",
        body: JSON.stringify({
          organizationId: actor.organizationId,
          keyId: created.result.id,
          gatewayKeyId,
          application,
          tiedAt,
          requestIds: tiedIds,
          sessions: { idle: idleSession, idleAt, live: liveSession, liveAt },
        }),
      });
      const delivered = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
        headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
        data: batch,
      });
      expect(delivered.status(), await delivered.text()).toBe(200);

      const listFor = (params: Record<string, string | number>) =>
        actor.api.get<Paginated<LogRow>>(REQUEST_LOGS_PATH, params);
      const sessionsFor = (params: Record<string, string>) =>
        actor.api.get<Paginated<SessionRow>>(SESSIONS_PATH, params);

      await test.step("Storage: the tied requests and both sessions are stored", async () => {
        await expect
          .poll(
            async () => (await listFor({ application, limit: 1 })).count,
            LOG_VISIBLE,
          )
          .toBe(TIED_ROWS);
        const [shape] = await probe.pg<{
          n: number;
          codes: number;
          times: number;
        }>(
          "SELECT count(*)::int AS n, count(DISTINCT status_code)::int AS codes, count(DISTINCT started_at)::int AS times FROM agentcc_request_log WHERE organization_id = $1 AND deleted = false AND metadata->>'application' = $2",
          [actor.organizationId, application],
        );
        expect(shape).toEqual({ n: TIED_ROWS, codes: 1, times: 1 });
        await expect
          .poll(
            async () =>
              probe.pg<{ session_id: string; status: string }>(
                "SELECT session_id, status FROM agentcc_session WHERE organization_id = $1 AND deleted = false AND session_id = ANY($2::text[]) ORDER BY session_id",
                [actor.organizationId, [idleSession, liveSession]],
              ),
            LOG_VISIBLE,
          )
          .toEqual([
            { session_id: idleSession, status: "active" },
            { session_id: liveSession, status: "active" },
          ]);
      });

      const ordered: Record<string, string[]> = {};
      await test.step("API: status-sorted pages return each tied request once", async () => {
        const directions: [string, string][] = [
          ["status_code", "ASC"],
          ["-status_code", "DESC"],
        ];
        for (const [ordering, direction] of directions) {
          const expected = (
            await probe.pg<{ request_id: string }>(
              `SELECT request_id FROM agentcc_request_log WHERE organization_id = $1 AND deleted = false AND metadata->>'application' = $2 ORDER BY status_code ${direction}, started_at DESC, id DESC`,
              [actor.organizationId, application],
            )
          ).map((row) => row.request_id);
          const paged: string[] = [];
          const pages = Math.ceil(TIED_ROWS / API_PAGE_SIZE);
          for (let n = 1; n <= pages; n += 1) {
            const res = await listFor({
              application,
              ordering,
              limit: API_PAGE_SIZE,
              page: n,
            });
            expect(res.count).toBe(TIED_ROWS);
            paged.push(...res.results.map((row) => row.request_id));
          }
          expect(new Set(paged).size, `${ordering} distinct ids`).toBe(
            TIED_ROWS,
          );
          expect([...paged].sort()).toEqual([...tiedIds].sort());
          expect(paged, `${ordering} page order`).toEqual(expected);
          ordered[ordering] = paged;
        }
      });

      await test.step("API: an export capped by max_rows streams its first rows", async () => {
        const exportRows = async (maxRows: number) => {
          const res = await actor.api.request<{ raw?: string }>(
            "get",
            EXPORT_PATH,
            {
              params: {
                application,
                ordering: "-status_code",
                export_format: "json",
                max_rows: maxRows,
              },
            },
          );
          const text =
            typeof res.body.raw === "string"
              ? res.body.raw
              : JSON.stringify(res.body);
          return { status: res.status, text };
        };
        const capped = await exportRows(EXPORT_ROWS);
        expect(capped.status, capped.text.slice(0, 300)).toBe(200);
        const cappedIds = capped.text
          .trim()
          .split("\n")
          .map(
            (line) => (JSON.parse(line) as { request_id: string }).request_id,
          );
        expect(cappedIds).toEqual(
          ordered["-status_code"].slice(0, EXPORT_ROWS),
        );

        const roomy = await exportRows(TIED_ROWS * 40);
        expect(roomy.status, roomy.text.slice(0, 300)).toBe(200);
        expect(
          roomy.text
            .trim()
            .split("\n")
            .map(
              (line) => (JSON.parse(line) as { request_id: string }).request_id,
            ),
        ).toEqual(ordered["-status_code"]);

        const refused = await exportRows(0);
        expect(refused.status).toBe(400);
        expect(refused.text).toContain("max_rows must be a positive integer");
      });

      await test.step("API: an idle session reads closed and the closed filter includes it", async () => {
        const both = await sessionsFor({ search: sessionPrefix, limit: "100" });
        const byId = new Map(both.results.map((row) => [row.session_id, row]));
        expect([...byId.keys()].sort()).toEqual([idleSession, liveSession]);
        const read = (row: SessionRow | undefined) => ({
          status: row?.status,
          closed_reason: row?.closed_reason,
          idle_timeout_seconds: row?.idle_timeout_seconds,
          first_request_at: isoOf(row?.first_request_at ?? null),
          last_request_at: isoOf(row?.last_request_at ?? null),
        });
        expect(read(byId.get(idleSession))).toEqual({
          status: "closed",
          closed_reason: "idle",
          idle_timeout_seconds: IDLE_TIMEOUT_SECONDS,
          first_request_at: idleAt,
          last_request_at: idleAt,
        });
        expect(read(byId.get(liveSession))).toEqual({
          status: "active",
          closed_reason: "",
          idle_timeout_seconds: IDLE_TIMEOUT_SECONDS,
          first_request_at: liveAt,
          last_request_at: liveAt,
        });
        const closed = await sessionsFor({
          search: sessionPrefix,
          status: "closed",
          limit: "100",
        });
        expect(closed.results.map((row) => row.session_id)).toEqual([
          idleSession,
        ]);
        const active = await sessionsFor({
          search: sessionPrefix,
          status: "active",
          limit: "100",
        });
        expect(active.results.map((row) => row.session_id)).toEqual([
          liveSession,
        ]);
      });

      const nav = () => page.getByRole("navigation", { name: "AI Gateway" });

      await test.step("UI: sign in and open Logs", async () => {
        await signInThroughPage(page, actor, { timeout: UI_READY });
        await page.getByTestId("omega-product-switcher").click();
        await page.getByRole("menuitem", { name: /AI Gateway/i }).click();
        await nav().getByRole("link", { name: "Logs", exact: true }).click();
      });

      await test.step("UI: filter Logs to the application", async () => {
        await page
          .getByRole("button", { name: "Filters", exact: true })
          .click();
        const drawer = page.locator(".MuiDrawer-paper").filter({
          has: page.getByRole("button", { name: "Close filters" }),
        });
        await drawer.getByPlaceholder("Select applications...").click();
        await page
          .getByRole("option", { name: application, exact: true })
          .click();
        await expect(drawer.locator(".MuiChip-label")).toHaveText(
          [application],
          { timeout: UI_READY },
        );
        await page.keyboard.press("Escape");
        const filtered = listResponse(page, REQUEST_LOGS_PATH, { application });
        await drawer
          .getByRole("button", { name: "Apply", exact: true })
          .click();
        await filtered;
      });

      await test.step("UI: ten rows per page", async () => {
        const resized = listResponse(page, REQUEST_LOGS_PATH, {
          application,
          limit: String(UI_PAGE_SIZE),
        });
        await page
          .getByRole("combobox", { name: "Rows per page" })
          .selectOption(String(UI_PAGE_SIZE));
        await resized;
      });

      const uiIds: string[] = [];
      const uiModels: string[] = [];
      const pageCount = Math.ceil(TIED_ROWS / UI_PAGE_SIZE);
      for (let n = 1; n <= pageCount; n += 1) {
        await test.step(`UI: page ${n} sorted by Status`, async () => {
          const shown = listResponse(page, REQUEST_LOGS_PATH, {
            application,
            ordering: "-status_code",
            limit: String(UI_PAGE_SIZE),
            page: String(n),
          });
          if (n === 1) await page.locator(STATUS_HEADER).click();
          else
            await page
              .getByRole("button", { name: "Next page", exact: true })
              .click();
          const rows = await resultsOf<LogRow>(await shown);
          const ids = rows.map((row) => row.request_id);
          const expectedModels = ids.map((id) => modelOf.get(id) ?? id);
          await expect
            .poll(
              async () =>
                (await page.locator(MODEL_CELL).allInnerTexts())
                  .map((text) => text.trim())
                  .sort(),
              { timeout: UI_READY },
            )
            .toEqual([...expectedModels].sort());
          uiIds.push(...ids);
          uiModels.push(...expectedModels);
        });
      }

      await test.step("UI: the pages together hold each tied request once", async () => {
        expect(new Set(uiIds).size).toBe(TIED_ROWS);
        expect(uiIds).toEqual(ordered["-status_code"]);
        expect([...uiModels].sort()).toEqual(
          tied.map((row) => row.model).sort(),
        );
      });

      const sessionRows = page.locator(ROWS);
      const rowAt = (iso: string) =>
        sessionRows.filter({
          has: page.locator(`[col-id="lastRequest"] time[datetime="${iso}"]`),
        });

      await test.step("UI: open Sessions and search for the seeded sessions", async () => {
        await nav()
          .getByRole("link", { name: "Sessions", exact: true })
          .click();
        const searched = listResponse(
          page,
          SESSIONS_PATH,
          { search: sessionPrefix },
          ["status"],
        );
        await page
          .getByPlaceholder("Search sessions by id or name")
          .fill(sessionPrefix);
        const rows = await resultsOf<SessionRow>(await searched);
        expect(rows.map((row) => row.session_id).sort()).toEqual([
          idleSession,
          liveSession,
        ]);
        await expect(sessionRows).toHaveCount(2, { timeout: UI_READY });
      });

      await test.step("UI: the idle session reads Closed and the live one Active", async () => {
        await expect(rowAt(idleAt)).toHaveCount(1, { timeout: UI_READY });
        await expect(rowAt(idleAt).locator('[col-id="status"]')).toHaveText(
          "Closed",
        );
        await expect(
          rowAt(idleAt).locator(`[col-id="status"] [title="${IDLE_DETAIL}"]`),
        ).toHaveCount(1);
        await expect(rowAt(liveAt)).toHaveCount(1);
        await expect(rowAt(liveAt).locator('[col-id="status"]')).toHaveText(
          "Active",
        );
      });

      const statusFilter = (label: string) =>
        page
          .getByRole("group", { name: "Status" })
          .getByRole("button", { name: label, exact: true });

      await test.step("UI: the Closed filter keeps only the idle session", async () => {
        const closed = listResponse(page, SESSIONS_PATH, {
          search: sessionPrefix,
          status: "closed",
        });
        await statusFilter("Closed").click();
        const rows = await resultsOf<SessionRow>(await closed);
        expect(rows.map((row) => row.session_id)).toEqual([idleSession]);
        await expect(sessionRows).toHaveCount(1, { timeout: UI_READY });
        await expect(rowAt(idleAt).locator('[col-id="status"]')).toHaveText(
          "Closed",
          { timeout: UI_READY },
        );
      });

      await test.step("UI: the Active filter keeps only the live session", async () => {
        const active = listResponse(page, SESSIONS_PATH, {
          search: sessionPrefix,
          status: "active",
        });
        await statusFilter("Active").click();
        const rows = await resultsOf<SessionRow>(await active);
        expect(rows.map((row) => row.session_id)).toEqual([liveSession]);
        await expect(sessionRows).toHaveCount(1, { timeout: UI_READY });
        await expect(rowAt(liveAt).locator('[col-id="status"]')).toHaveText(
          "Active",
          { timeout: UI_READY },
        );
      });
    } finally {
      await req.dispose();
    }
  },
);
