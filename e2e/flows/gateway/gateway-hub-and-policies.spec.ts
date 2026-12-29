import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

const UI_READY = 60_000;

test(
  "GW-E2E-026: gateway connectors, hub redirects, hidden policies redirect, playground fallback, billing redirect, and not-found route behave cleanly",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-026",
      area: "gateway",
      userGoal:
        "A user navigates gateway connectors and alias URLs, unified MCP hub redirects, hidden policy redirects, empty playground fallback, billing redirect, and unknown gateway URLs without crashes",
      steps: [
        "open /dashboard/gateway/connectors and verify the connectors page frame and heading render cleanly",
        "open /dashboard/gateway/integrations and /dashboard/connectors aliases and verify redirect to /dashboard/gateway/connectors",
        "open /dashboard/gateway/mcp, /dashboard/gateway/mcp/servers, /dashboard/gateway/mcp-tools, and /dashboard/mcp and verify unified hub query redirects",
        "open /dashboard/gateway/policies and /dashboard/gateway/policies/access and verify hidden-page redirect to Guardrails",
        "open /dashboard/gateway/playground without model query params and verify gateway not-found state",
        "open /dashboard/gateway/billing and verify billing redirect resolves cleanly",
        "open an unknown gateway path and click Go to overview to return to Gateway Overview",
      ],
      browserChecks: [
        "/dashboard/gateway/connectors and its /integrations and /dashboard/connectors aliases land on /dashboard/gateway/connectors with the integrations-page frame and Connectors heading",
        "/dashboard/gateway/mcp*, /mcp-tools, and /dashboard/mcp rewrite to /dashboard/gateway/connectors with hub=mcp search parameters",
        "/dashboard/gateway/policies and /policies/access redirect to /dashboard/gateway/guardrails rendering the Guardrails heading",
        "/dashboard/gateway/playground without parameters and unknown /dashboard/gateway/* URLs render the gateway-not-found screen, and Go to overview navigates to /dashboard/gateway",
      ],
    }),
  },
  async ({ page }) => {
    test.setTimeout(300_000);

    await page.goto("/dashboard/gateway/connectors", {
      waitUntil: "domcontentloaded",
    });
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });
    await expect(
      page.getByRole("heading", { level: 1, name: /^Connectors/ }),
    ).toBeVisible({ timeout: UI_READY });

    await page.goto("/dashboard/gateway/integrations", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(/\/dashboard\/gateway\/connectors\/?$/, {
      timeout: UI_READY,
    });
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });

    await page.goto("/dashboard/connectors", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(/\/dashboard\/gateway\/connectors\/?$/, {
      timeout: UI_READY,
    });
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });

    await page.goto("/dashboard/gateway/mcp", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(
      /\/dashboard\/gateway\/connectors\?.*hub=mcp/,
      { timeout: UI_READY },
    );
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });

    await page.goto("/dashboard/gateway/mcp/servers", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(
      /\/dashboard\/gateway\/connectors\?.*hub=mcp.*sub=servers/,
      { timeout: UI_READY },
    );
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });

    await page.goto("/dashboard/gateway/mcp-tools", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(
      /\/dashboard\/gateway\/connectors\?.*hub=mcp/,
      { timeout: UI_READY },
    );
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });

    await page.goto("/dashboard/mcp", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(
      /\/dashboard\/gateway\/connectors\?.*hub=mcp/,
      { timeout: UI_READY },
    );
    await expect(page.getByTestId("integrations-page")).toBeVisible({
      timeout: UI_READY,
    });

    await page.goto("/dashboard/gateway/policies", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(/\/dashboard\/gateway\/guardrails\/?$/, {
      timeout: UI_READY,
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Guardrails" }),
    ).toBeVisible({ timeout: UI_READY });

    await page.goto("/dashboard/gateway/policies/access", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(/\/dashboard\/gateway\/guardrails\/?$/, {
      timeout: UI_READY,
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Guardrails" }),
    ).toBeVisible({ timeout: UI_READY });

    await page.goto("/dashboard/gateway/playground", {
      waitUntil: "domcontentloaded",
    });
    await expect(page.getByTestId("gateway-not-found")).toBeVisible({
      timeout: UI_READY,
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Page not found" }),
    ).toBeVisible({ timeout: UI_READY });

    await page.goto("/dashboard/gateway/billing", {
      waitUntil: "domcontentloaded",
    });
    await expect(page).toHaveURL(
      /\/dashboard\/(settings\/billing|gateway\/?$)/,
      { timeout: UI_READY },
    );

    await page.goto("/dashboard/gateway/nonexistent-e2e-route", {
      waitUntil: "domcontentloaded",
    });
    await expect(page.getByTestId("gateway-not-found")).toBeVisible({
      timeout: UI_READY,
    });
    await expect(
      page.getByText("This AI Gateway page does not exist"),
    ).toBeVisible({ timeout: UI_READY });
    await page.getByRole("button", { name: "Go to overview" }).click();
    await expect(page).toHaveURL(/\/dashboard\/gateway\/?$/, {
      timeout: UI_READY,
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Overview" }),
    ).toBeVisible({ timeout: UI_READY });
  },
);
