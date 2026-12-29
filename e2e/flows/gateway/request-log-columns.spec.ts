import { newBackendRequest } from "../../lib/backend-request";
import type { Locator, Page, Route } from "@playwright/test";
import { test, expect } from "../../lib/scope-actors";
import { POLL } from "../../lib/state-probe";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";

// Pinned off the running system, like request-log-tags.spec.ts: the logs
// webhook the gateway flushes to, the request-logs list endpoint, the
// org-scoped custom-property declaration endpoint the Columns picker reads
// (AgentccCustomPropertySchemaViewSet), the browser-local preference key the
// picker writes (frontend/src/sections/gateway/logs/columns/columnPrefsStorage.js),
// the cell preview length (columns/formatMetadataValue.js PREVIEW_LIMIT) and the
// Request Logs search box that sits before Filters and Columns
// (RequestExplorerSection.jsx).
const LOGS_WEBHOOK_PATH = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
const REQUEST_LOGS_PATH = "/agentcc/request-logs/";
const CUSTOM_PROPERTIES_PATH = "/agentcc/custom-properties/";
const STORAGE_PREFIX = "agentcc.requestLogs.columns.v1";
const PREVIEW_LIMIT = 80;
const SEARCH_PLACEHOLDER = "Search model, provider, request id, error";
const DEFAULT_BUILTINS = [
  "Timestamp",
  "Status",
  "Model",
  "Provider",
  "Latency",
  "Cost",
  "Tokens",
  "Application",
  "Service",
  "Session ID",
];
const DEFAULT_HIDDEN = [
  "builtin:application",
  "builtin:service",
  "builtin:sessionId",
];
const DEFAULT_HEADERS = [
  "Timestamp",
  "Status",
  "Model",
  "Provider",
  "Latency",
  "Cost",
  "Tokens",
];
// The built-in order once `Model` has moved down past `Provider` and `Latency`.
const REORDERED_BUILTINS = [
  "Timestamp",
  "Status",
  "Provider",
  "Latency",
  "Model",
  "Cost",
  "Tokens",
  "Application",
  "Service",
  "Session ID",
];
// Covers this fixture's picker and table tab stops: Close, search, each
// checkbox and enabled move arrow, plus labels whose text is actually clipped.
const MAX_TAB_PRESSES = 80;
const LOG_VISIBLE = POLL.ASYNC_JOB;
const UI_READY = 60_000;
// Each UI step waits on at most one page load: its UI_READY plus 15 s for the
// keyboard and local assertions around it, so an assertion that runs out
// reports its own diff before the step's deadline.
const STEP_BUDGET = UI_READY + 15_000;

interface RequestLogRow {
  request_id: string;
  metadata: Record<string, string>;
}
interface Paginated<T> {
  count: number;
  results: T[];
}
interface CustomProperty {
  id: string;
  name: string;
  organization: string;
}

// Keyboard only: press `key` until `target` holds focus, then assert it, so a
// control the keyboard cannot reach fails here by name.
async function pressUntilFocused(
  page: Page,
  target: Locator,
  key: "Tab" | "Shift+Tab",
) {
  for (let presses = 0; presses < MAX_TAB_PRESSES; presses += 1) {
    if (await target.evaluate((el) => el === document.activeElement)) break;
    await page.keyboard.press(key);
  }
  await expect(target).toBeFocused({ timeout: UI_READY });
}

test(
  "GW-E2E-003: a platform engineer adds a declared custom property as a Request Logs column",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-003",
      area: "gateway",
      userGoal:
        "A platform engineer shows a declared custom property beside the built-in Request Logs columns, keeps that choice across reloads in this browser, and never sees it under another organization",
      steps: [
        "declare a custom property with a minted `tenant_<suffix>` name in an organization of its own",
        "mint a gateway API key and deliver four gateway requests on the logs webhook, three carrying tenant metadata, one longer than the 80-character cell preview",
        "open Request Logs, Tab to Columns and press Enter to open the picker",
        "by keyboard only, Space hides `Provider`, Enter moves `Model` down twice and `Tokens` to the end of the built-ins and back, Space checks the tenant column, Escape closes the picker",
        "Tab to the truncated tenant value",
        "reload the page",
        "reset to default, then check the tenant column again",
        "hide `Provider`, then reload while the browser fails every declaration list GET with a 500 through page.route, React Query’s automatic retry included",
        "let the declaration list through again and press Retry",
        "open Request Logs as a second identity, in its own organization and browser context, holding a copy of the first preference record",
        "delete the declaration, reopen the picker and remove the entry listed as no longer declared",
      ],
      backendChecks: [
        "the declaration is stored in PG agentcc_custom_property_schema under the flow’s organization and is its only declaration",
        "the table renders the tenant value per row and `-` where the row carries none",
        "selecting and reordering columns issues no per-row request-log detail call and at most one declaration list call",
        "the selection and order survive a reload for the same user, org and browser",
        "reset restores the ten default headers, renders no tenant cell and removes only this preference record",
        "while the browser-injected 500 answers every declaration list attempt, the saved built-in columns render and stay usable, no saved custom column name reaches the page and the saved record is unchanged",
        "Retry is answered by the real API and restores the tenant column and its row values, leaving the saved record byte-identical",
        "the second org never sees the first org’s tenant column, declaration or saved record",
        "after the declaration is deleted the saved column is listed as no longer declared and is not rendered",
        "Remove drops the stale tenant id from the saved record and keeps the rest of it",
      ],
      browserChecks: [
        "the chart above the table counts the four requests over time",
        "the picker opens, toggles, reorders and closes by keyboard alone: focus stays on the pressed Move button, moves to the opposite Move button when the column reaches the end of its group, and returns to Columns on Escape",
        "a tenant value longer than 80 characters shows its preview in the cell, and Tab to it shows the full value in a tooltip",
      ],
    }),
  },
  async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
    // scopeActors provisioning 120 + seeding 30 + LOG_VISIBLE 60 + nine UI steps
    // of STEP_BUDGET 75 (675) + teardown/headroom 30.
    test.setTimeout(915_000);
    // An organization per test: GW-E2E-001 asserts exact org-wide request-log
    // sets on the worker-scoped actor, so these logs must not land there.
    const owner = scopes.ownerA;
    const other = scopes.ownerB;
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const application = `e2e-app-${suffix}`;
    const propertyName = `tenant_${suffix}`;
    const longTenant = `${"long-tenant-value-".repeat(5)}${suffix}`;
    const longPreview = `${longTenant.slice(0, PREVIEW_LIMIT - 1)}…`;
    // Newest first, the table's default -started_at order.
    // A row without the property shows the gateway's missing-value mark, an em dash
    // (columns/formatMetadataValue.js EMPTY_TEXT = utils/formatters.js EMPTY).
    const tenantColumnText = [longPreview, "globex", "—", "acme"];
    const storageKey = `${STORAGE_PREFIX}:${owner.userId}:${owner.organizationId}:requests`;

    const declared = await owner.api.post<{ result: CustomProperty }>(
      CUSTOM_PROPERTIES_PATH,
      {
        name: propertyName,
        description: `e2e ${suffix}`,
        property_type: "string",
        required: false,
        allowed_values: [],
      },
    );
    expect(declared.result.organization).toBe(owner.organizationId);

    const created = await owner.api.post<{
      result: { gateway_key_id: string };
    }>("/agentcc/api-keys/", { name: `e2e-gw-${suffix}` });
    const gatewayKeyId = created.result.gateway_key_id;

    const req = await newBackendRequest();
    try {
      const deliver = async (
        index: number,
        metadata: Record<string, string>,
      ) => {
        const res = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
          headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
          data: {
            logs: [
              {
                request_id: `e2e-gw-${suffix}-${index}`,
                auth_key_id: gatewayKeyId,
                model: "gpt-4o-mini",
                provider: "openai",
                status_code: 200,
                latency_ms: 120,
                total_tokens: 42,
                cost: "0.000420",
                timestamp: new Date(Date.now() + index * 1000).toISOString(),
                // The gateway stamps the key's org on every entry; ingestion
                // quarantines a live key's entry without that stamp.
                metadata: {
                  org_id: owner.organizationId,
                  application,
                  ...metadata,
                },
              },
            ],
          },
        });
        expect(res.status(), await res.text()).toBe(200);
      };

      await deliver(1, { [propertyName]: "acme" });
      await deliver(2, {});
      await deliver(3, { [propertyName]: "globex" });
      await deliver(4, { [propertyName]: longTenant });
    } finally {
      await req.dispose();
    }

    await testInfo.attach("seeded", {
      contentType: "application/json",
      body: JSON.stringify(
        {
          suffix,
          organizationId: owner.organizationId,
          userId: owner.userId,
          application,
          propertyName,
          declarationId: declared.result.id,
          gatewayKeyId,
          requestIds: [1, 2, 3, 4].map((index) => `e2e-gw-${suffix}-${index}`),
          storageKey,
        },
        null,
        2,
      ),
    });

    const context = await scopes.openContext(browser, owner);
    const page = await context.newPage();
    const columnsButton = page.getByRole("button", { name: "Columns" });
    const dialog = page.getByRole("dialog", { name: "Choose columns" });
    // AG Grid places header cells by position and keeps their DOM order as created, so a
    // column moved in Choose columns shows in its new place while its node stays put. Read
    // the labels in displayed order: by aria-colindex, the grid's own column position.
    const displayedHeaders = () =>
      page.locator(".ag-header-cell").evaluateAll((cells) =>
        cells
          .filter((cell) => cell.querySelector(".ag-header-cell-text"))
          .map((cell) => ({
            index: Number(cell.getAttribute("aria-colindex")),
            text: ((cell.querySelector(".ag-header-cell-text") as HTMLElement).innerText ?? "")
              .replace(/\s+/g, " ")
              .trim(),
          }))
          .sort((a, b) => a.index - b.index)
          .map((header) => header.text),
      );
    const rows = page.locator(".ag-center-cols-container .ag-row");
    const tenantCells = page.locator(
      `.ag-center-cols-container .ag-row [col-id="metadata:${propertyName}"]`,
    );
    const tenantColumn = page.locator(
      `[col-id="metadata:${propertyName}"]`,
    );
    const savedHeaders = [
      ...REORDERED_BUILTINS.filter(
        (h) => !["Provider", "Application", "Service", "Session ID"].includes(h),
      ),
      propertyName,
    ];
    const readRecord = () =>
      page.evaluate((key) => localStorage.getItem(key), storageKey);

    await test.step("API: the declaration and the tagged requests are stored under the org", async () => {
      await expect
        .poll(
          async () =>
            (
              await owner.api.get<Paginated<RequestLogRow>>(REQUEST_LOGS_PATH, {
                application,
              })
            ).count,
          LOG_VISIBLE,
        )
        .toBe(4);
      const stored = await probe.pg<{ name: string }>(
        "SELECT name FROM agentcc_custom_property_schema WHERE organization_id = $1 AND deleted = false",
        [owner.organizationId],
      );
      expect(stored.map((row) => row.name)).toEqual([propertyName]);
    });

    await test.step(
      "UI: Request Logs opens with the default columns and no saved record",
      async () => {
        await page.goto(`/dashboard/gateway/logs?application=${application}`, {
          waitUntil: "domcontentloaded",
        });
        await expect(rows).toHaveCount(4, { timeout: UI_READY });
        // The strip above the table counts the requests that the table lists.
        await expect(
          page
            .getByTestId("request-volume")
            .getByRole("img", { name: /: 4 requests, 0 errors/ }),
        ).toBeVisible({ timeout: UI_READY });
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(DEFAULT_HEADERS);
        expect(await readRecord()).toBeNull();
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: the keyboard alone adds the tenant column, hides Provider and reorders",
      async () => {
        const detailCalls: string[] = [];
        const declarationCalls: string[] = [];
        const listCalls: string[] = [];
        const onRequest = (r: { url: () => string }) => {
          const url = r.url();
          if (/\/agentcc\/request-logs\/[0-9a-f-]{36}\/?(\?|$)/.test(url))
            detailCalls.push(url);
          if (url.includes(CUSTOM_PROPERTIES_PATH)) declarationCalls.push(url);
          if (/\/agentcc\/request-logs\/?\?/.test(url)) listCalls.push(url);
        };
        page.on("request", onRequest);
        const listCallsBefore = listCalls.length;

        // Keyboard only from here, starting in the search box.
        await expect(columnsButton).toBeEnabled({ timeout: UI_READY });
        await page.getByPlaceholder(SEARCH_PLACEHOLDER).focus();
        await pressUntilFocused(page, columnsButton, "Tab");
        await page.keyboard.press("Enter");
        await expect(dialog).toBeVisible({ timeout: UI_READY });
        await expect
          .poll(
            () => dialog.evaluate((el) => el.contains(document.activeElement)),
            {
              timeout: UI_READY,
            },
          )
          .toBe(true);
        await expect(
          dialog.getByRole("checkbox", { name: "Timestamp (always visible)" }),
        ).toBeDisabled({
          timeout: UI_READY,
        });
        const tenantBox = dialog.getByRole("checkbox", { name: propertyName });
        await expect(tenantBox).not.toBeChecked({ timeout: UI_READY });

        const provider = dialog.getByRole("checkbox", { name: "Provider" });
        await pressUntilFocused(page, provider, "Tab");
        await page.keyboard.press("Space");
        await expect(provider).not.toBeChecked({ timeout: UI_READY });

        // Enter moves the column and focus stays on the pressed button; when the
        // column reaches the end of its group focus moves to its other Move button.
        const pickerOrder = dialog.locator('label:has(input[type="checkbox"])');
        // The callback runs in the page, so the count travels as its argument.
        const builtinLabels = () =>
          pickerOrder.evaluateAll(
            (els, count) => els.slice(0, count).map((e) => e.textContent?.trim() ?? ""),
            DEFAULT_BUILTINS.length,
          );
        const modelDown = dialog.getByRole("button", {
          name: "Move Model down",
        });
        await pressUntilFocused(page, modelDown, "Shift+Tab");
        await page.keyboard.press("Enter");
        await expect(pickerOrder.nth(3)).toHaveText("Model", {
          timeout: UI_READY,
        });
        await expect(modelDown).toBeFocused({ timeout: UI_READY });
        await page.keyboard.press("Enter");
        await expect.poll(builtinLabels, { timeout: UI_READY }).toEqual(REORDERED_BUILTINS);
        await expect(pickerOrder.last()).toHaveText(propertyName, {
          timeout: UI_READY,
        });
        await expect(modelDown).toBeFocused({ timeout: UI_READY });

        const serviceDown = dialog.getByRole("button", {
          name: "Move Service down",
        });
        const serviceUp = dialog.getByRole("button", { name: "Move Service up" });
        await pressUntilFocused(page, serviceDown, "Tab");
        await page.keyboard.press("Enter");
        await expect
          .poll(builtinLabels, { timeout: UI_READY })
          .toEqual([...REORDERED_BUILTINS.slice(0, 8), "Session ID", "Service"]);
        await expect(serviceDown).toBeDisabled({ timeout: UI_READY });
        await expect(serviceUp).toBeFocused({ timeout: UI_READY });
        await page.keyboard.press("Enter");
        await expect.poll(builtinLabels, { timeout: UI_READY }).toEqual(REORDERED_BUILTINS);
        await expect(serviceUp).toBeFocused({ timeout: UI_READY });

        await pressUntilFocused(page, tenantBox, "Tab");
        await page.keyboard.press("Space");
        await expect(tenantBox).toBeChecked({ timeout: UI_READY });
        await page.keyboard.press("Escape");
        await expect(dialog).toBeHidden({ timeout: UI_READY });
        await expect(columnsButton).toBeFocused({ timeout: UI_READY });

        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(savedHeaders);
        await expect(tenantCells).toHaveText(tenantColumnText, {
          timeout: UI_READY,
        });
        // Custom headers carry no sort control and the URL keeps its filters.
        expect(page.url()).toContain(`application=${application}`);
        expect(page.url()).not.toContain("sort=");

        page.off("request", onRequest);
        expect(detailCalls).toEqual([]);
        expect(declarationCalls.length).toBeLessThanOrEqual(1);
        expect(listCalls.length - listCallsBefore).toBe(0);

        const record = JSON.parse((await readRecord()) || "null");
        expect(record).toMatchObject({
          v: 1,
          hidden: [...DEFAULT_HIDDEN, "builtin:provider"],
        });
        expect(record.columns.map((c: { id: string }) => c.id)).toContain(
          `metadata:${propertyName}`,
        );
        expect(JSON.stringify(record)).not.toContain("acme");
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: Tab reaches the truncated tenant value and its tooltip shows it in full",
      async () => {
        await expect(columnsButton).toBeFocused({ timeout: UI_READY });
        // The grid moves the keyboard from cell to cell and focuses the cell itself,
        // never the value inside it; the value's tooltip follows its cell's keyboard
        // focus (RequestTable passes eGridCell to MetadataValue). So Tab reaches the
        // tenant cell that holds the preview, and the tooltip then shows the full value.
        await pressUntilFocused(
          page,
          tenantCells.filter({
            has: page.getByText(longPreview, { exact: true }),
          }),
          "Tab",
        );
        await expect(
          page.getByRole("tooltip", { name: longTenant, exact: true }),
        ).toHaveText(longTenant, {
          timeout: UI_READY,
        });
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: the selection survives a reload and reset clears only this record",
      async () => {
        await page.reload({ waitUntil: "domcontentloaded" });
        await expect(tenantCells).toHaveText(tenantColumnText, {
          timeout: UI_READY,
        });
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(savedHeaders);

        const foreignKey = `${STORAGE_PREFIX}:other-user:${owner.organizationId}:requests`;
        await page.evaluate(
          ([key, value]) => localStorage.setItem(key, value),
          [
            foreignKey,
            '{"v":1,"columns":[{"id":"builtin:startedAt"}],"hidden":[]}',
          ],
        );

        await columnsButton.click();
        await dialog.getByRole("button", { name: "Reset to default" }).click();
        await page.keyboard.press("Escape");
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(DEFAULT_HEADERS);
        await expect(tenantColumn).toHaveCount(0, { timeout: UI_READY });
        expect(await readRecord()).toBeNull();
        expect(
          await page.evaluate((key) => localStorage.getItem(key), foreignKey),
        ).not.toBeNull();

        // Put the tenant column back for the remaining steps.
        await columnsButton.click();
        await dialog.getByRole("checkbox", { name: propertyName }).check();
        await page.keyboard.press("Escape");
        await expect(tenantCells).toHaveCount(4, { timeout: UI_READY });
      },
      { timeout: STEP_BUDGET },
    );

    const savedBuiltins = DEFAULT_HEADERS.filter((h) => h !== "Provider");
    const retry = dialog.getByRole("button", {
      name: "Try again loading custom properties",
    });
    const customNameOnPage = async () => ({
      text: await page.getByText(propertyName, { exact: true }).count(),
      column: await tenantColumn.count(),
    });
    let savedRecord: string | null = null;

    // Fail only the declaration list GET, in the browser, on every attempt the
    // app makes (React Query's automatic retry included); every other request
    // reaches the real backend. The first attempt is held so loading is observable.
    const failedCalls: string[] = [];
    let releaseFirst = () => {};
    const firstHeld = new Promise<void>((resolve) => {
      releaseFirst = resolve;
    });
    const isDeclarationList = (url: URL) =>
      url.pathname.endsWith(CUSTOM_PROPERTIES_PATH);
    const failDeclarationList = async (route: Route) => {
      const intercepted = route.request();
      if (intercepted.method() !== "GET") return route.fallback();
      failedCalls.push(intercepted.url());
      if (failedCalls.length === 1) await firstHeld;
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: {
          "access-control-allow-origin":
            (await intercepted.headerValue("origin")) ??
            new URL(E2E.appUrl).origin,
          "access-control-allow-credentials": "true",
        },
        body: JSON.stringify({
          status: false,
          result: "e2e: declaration list unavailable",
        }),
      });
    };

    await test.step(
      "UI: with the declaration list failing in the browser, the saved built-ins render and the picker reports loading",
      async () => {
        // A saved built-in change beside the custom column, so the failure path
        // has a non-default built-in layout to keep.
        await columnsButton.click();
        await dialog.getByRole("checkbox", { name: "Provider" }).uncheck();
        await page.keyboard.press("Escape");
        await expect
          .poll(displayedHeaders, { timeout: UI_READY })
          .toEqual([...savedBuiltins, propertyName]);
        savedRecord = await readRecord();
        expect(JSON.parse(savedRecord || "null")).toMatchObject({
          v: 1,
          hidden: [...DEFAULT_HIDDEN, "builtin:provider"],
        });
        expect(savedRecord).toContain(`metadata:${propertyName}`);

        await page.route(isDeclarationList, failDeclarationList);
        await page.reload({ waitUntil: "domcontentloaded" });
        await expect(rows).toHaveCount(4, { timeout: UI_READY });
        await expect
          .poll(() => failedCalls.length, { timeout: UI_READY })
          .toBe(1);
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(savedBuiltins);
        await columnsButton.click();
        await expect(
          dialog
            .getByRole("status", {
              name: "Loading custom properties",
              exact: true,
            })
            .getByText("1 saved custom column unavailable.", { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        expect(await customNameOnPage()).toEqual({ text: 0, column: 0 });
        expect(await readRecord()).toBe(savedRecord);
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: after the app’s own retry fails, the built-ins stay usable and nothing custom renders",
      async () => {
        releaseFirst();
        await expect(retry).toBeVisible({ timeout: UI_READY });
        await expect(
          dialog.getByText(
            "Couldn't load custom properties. 1 saved custom column unavailable.",
          ),
        ).toBeVisible({ timeout: UI_READY });
        await testInfo.attach("declaration-list-failures", {
          contentType: "application/json",
          body: JSON.stringify({ failedCalls }, null, 2),
        });
        // The error is what the app reached after its own retry, not one 500.
        expect(failedCalls.length).toBeGreaterThanOrEqual(2);
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(savedBuiltins);
        expect(await customNameOnPage()).toEqual({ text: 0, column: 0 });
        expect(await readRecord()).toBe(savedRecord);

        // Built-in columns stay usable while declarations fail.
        await dialog.getByRole("checkbox", { name: "Model" }).uncheck();
        await expect
          .poll(displayedHeaders, { timeout: UI_READY })
          .toEqual(savedBuiltins.filter((h) => h !== "Model"));
        await dialog.getByRole("checkbox", { name: "Model" }).check();
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(savedBuiltins);
        expect(await customNameOnPage()).toEqual({ text: 0, column: 0 });
        expect(await readRecord()).toBe(savedRecord);
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: Retry is answered by the real API and restores the tenant column",
      async () => {
        // Let the list through again, then use the product's own Retry.
        await page.unroute(isDeclarationList, failDeclarationList);
        const failedBeforeRetry = failedCalls.length;
        const recovered = page.waitForResponse(
          (r) =>
            isDeclarationList(new URL(r.url())) &&
            r.request().method() === "GET",
          { timeout: UI_READY },
        );
        await retry.click();
        expect((await recovered).status()).toBe(200);
        await expect(
          dialog.getByRole("checkbox", { name: propertyName }),
        ).toBeChecked({
          timeout: UI_READY,
        });
        await page.keyboard.press("Escape");
        await expect
          .poll(displayedHeaders, { timeout: UI_READY })
          .toEqual([...savedBuiltins, propertyName]);
        await expect(tenantCells).toHaveText(tenantColumnText, {
          timeout: UI_READY,
        });
        expect(failedCalls.length).toBe(failedBeforeRetry);
        expect(await readRecord()).toBe(savedRecord);
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: a separate identity in its own org cannot reuse a copied first-identity record",
      async () => {
        const otherKey = `${STORAGE_PREFIX}:${other.userId}:${other.organizationId}:requests`;
        const firstRecord = (await readRecord()) ?? "";
        // The copied record hides Provider, so applying it would change the headers.
        expect(JSON.parse(firstRecord || "null")).toMatchObject({
          hidden: [...DEFAULT_HIDDEN, "builtin:provider"],
        });
        expect(firstRecord).toContain(`metadata:${propertyName}`);
        await testInfo.attach("seeded-second-identity", {
          contentType: "application/json",
          body: JSON.stringify(
            {
              organizationId: other.organizationId,
              userId: other.userId,
              storageKey: otherKey,
              copiedStorageKey: storageKey,
              copiedRecord: firstRecord,
            },
            null,
            2,
          ),
        });

        const otherContext = await scopes.openContext(browser, other);
        // Put the first identity's record into this browser profile before the
        // app boots, to prove the key, not the profile, scopes the preference.
        await otherContext.addInitScript(
          ([key, value]) => localStorage.setItem(key, value),
          [storageKey, firstRecord],
        );
        const otherPage = await otherContext.newPage();
        const declarationRequests: string[] = [];
        otherPage.on("request", (r) => {
          if (r.url().includes(CUSTOM_PROPERTIES_PATH)) {
            declarationRequests.push(r.headers()["x-organization-id"] || "");
          }
        });
        await otherPage.goto("/dashboard/gateway/logs", {
          waitUntil: "domcontentloaded",
        });
        // This organization has no requests, so the page shows its empty state in
        // place of the grid and there are no column headers to read. Choose columns
        // lists the columns that apply, in order, so the check below reads it.
        await expect(
          otherPage.getByText("No requests yet", { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        const otherColumns = otherPage.getByRole("button", { name: "Columns" });
        await expect(otherColumns).toBeVisible({ timeout: UI_READY });
        await otherColumns.click();
        const otherDialog = otherPage.getByRole("dialog", {
          name: "Choose columns",
        });
        await expect(
          otherDialog.getByText("No custom properties declared"),
        ).toBeVisible({
          timeout: UI_READY,
        });
        // The defaults, not the copied record: it hides Provider, so applying it
        // would leave Provider unchecked. Timestamp is locked, and its checkbox is
        // named "Timestamp (always visible)".
        const defaultChecked = DEFAULT_HEADERS.map((header) =>
          header === "Timestamp" ? "Timestamp (always visible)" : header,
        );
        await expect
          .poll(
            () =>
              otherDialog
                .getByRole("checkbox", { checked: true })
                .evaluateAll((boxes) =>
                  boxes.map((box) => box.getAttribute("aria-label") ?? ""),
                ),
            { timeout: UI_READY },
          )
          .toEqual(defaultChecked);
        await expect(otherPage.getByText(propertyName)).toHaveCount(0, {
          timeout: UI_READY,
        });
        await expect(
          otherPage.locator(`[col-id="metadata:${propertyName}"]`),
        ).toHaveCount(0, {
          timeout: UI_READY,
        });
        expect(
          await otherPage.evaluate(
            (key) => localStorage.getItem(key),
            otherKey,
          ),
        ).toBeNull();
        expect(new Set(declarationRequests)).toEqual(
          new Set([other.organizationId]),
        );
        await otherContext.close();
      },
      { timeout: STEP_BUDGET },
    );

    await test.step(
      "UI: a deleted declaration is listed as no longer declared, not rendered, and Remove drops it",
      async () => {
        await owner.api.delete(
          `${CUSTOM_PROPERTIES_PATH}${declared.result.id}/`,
        );
        await page.reload({ waitUntil: "domcontentloaded" });
        await expect(rows).toHaveCount(4, { timeout: UI_READY });
        await columnsButton.click();
        // Stale entries are listed only once the declaration list has loaded, so
        // the headers below are read after it resolved.
        await expect(dialog.getByText("No longer declared")).toBeVisible({
          timeout: UI_READY,
        });
        await expect.poll(displayedHeaders, { timeout: UI_READY }).toEqual(savedBuiltins);
        await expect(tenantColumn).toHaveCount(0, { timeout: UI_READY });

        const before = JSON.parse((await readRecord()) || "null");
        expect(before.columns.map((c: { id: string }) => c.id)).toContain(
          `metadata:${propertyName}`,
        );
        await dialog
          .getByRole("button", { name: `Remove ${propertyName}` })
          .click();
        await expect(dialog.getByText("No longer declared")).toHaveCount(0, {
          timeout: UI_READY,
        });
        expect(JSON.parse((await readRecord()) || "null")).toEqual({
          ...before,
          columns: before.columns.filter(
            (c: { id: string }) => c.id !== `metadata:${propertyName}`,
          ),
        });
      },
      { timeout: STEP_BUDGET },
    );
  },
);
