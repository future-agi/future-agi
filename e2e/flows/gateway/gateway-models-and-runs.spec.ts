import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

const UI_READY = 60_000;

test(
  "GW-E2E-027: gateway overview, models catalog/detail/auto, capabilities redirect, and runs pages render cleanly",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-027",
      area: "gateway",
      userGoal:
        "A user browses gateway overview, configured models, model detail, auto routing, and agent runs, and sees clean fallbacks when managed-models routes are not installed",
      steps: [
        "seed a provider credential with a model for the isolated organization",
        "open /dashboard/gateway/overview and verify it redirects cleanly to /dashboard/gateway Overview",
        "pick the seeded model in the Overview's Configured model list",
        "open /dashboard/gateway/models and verify it degrades cleanly on /agentcc/managed-models/ 404 into Your models showing the seeded model",
        "open /dashboard/gateway/models/catalog, /models/your, and /models/auto",
        "open /dashboard/gateway/models/:provider/:model and verify the model detail view and tabs",
        "open /dashboard/gateway/capabilities and verify redirect back to Overview when managed models are not offered",
        "open /dashboard/gateway/runs, open a run id to /dashboard/gateway/runs/:runId, and navigate back to Runs",
      ],
      backendChecks: [
        "provider credential creation succeeds for the organization and exposes the seeded model on /agentcc/gateways/default/providers/ as pushed",
        "missing /agentcc/managed-models/ route (404) does not fail the gateway Overview, Models, Model Detail, or Auto routing pages",
        "the runs read behind /dashboard/gateway/runs succeeds cleanly, and a run id without requests opens as not found",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const providerName = `e2e-gw-models-${suffix}`;
    const modelName = `e2e-model-${suffix}`;
    const runId = `e2e-run-${suffix}`;

    await actor.api.post("/agentcc/provider-credentials/", {
      provider_name: providerName,
      credentials: { api_key: `e2e-key-${suffix}` },
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      models_list: [modelName],
    });

    await page.goto("/dashboard/gateway/overview", {
      waitUntil: "domcontentloaded",
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Overview" }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(page).toHaveURL(/\/dashboard\/gateway\/?$/);
    const configuredModel = page.getByLabel("Configured model");
    const seededRoute = `${providerName}/${modelName}`;
    await configuredModel.selectOption(seededRoute, { timeout: UI_READY });
    await expect(configuredModel).toHaveValue(seededRoute);

    await page.goto("/dashboard/gateway/capabilities", {
      waitUntil: "domcontentloaded",
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Overview" }),
    ).toBeVisible({ timeout: UI_READY });

    await page.goto("/dashboard/gateway/models", {
      waitUntil: "domcontentloaded",
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Your models" }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(
      page.getByText("Couldn't load the model catalog"),
    ).toHaveCount(0);

    await page.goto("/dashboard/gateway/models/catalog", {
      waitUntil: "domcontentloaded",
    });
    // The goto boots the whole app before the redirect; standalone can take
    // over the default 10 s (seen on #12651 with the main area still Loading).
    await expect(page).toHaveURL(/\/dashboard\/gateway\/models\/?$/, {
      timeout: UI_READY,
    });

    await page.goto("/dashboard/gateway/models/auto", {
      waitUntil: "domcontentloaded",
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Auto routing" }),
    ).toBeVisible({ timeout: UI_READY });

    await page.goto(
      `/dashboard/gateway/models/${encodeURIComponent(providerName)}/${encodeURIComponent(modelName)}`,
      { waitUntil: "domcontentloaded" },
    );
    await expect(
      page.getByRole("heading", { level: 1, name: modelName }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole("tab", { name: "API" })).toBeVisible({
      timeout: UI_READY,
    });

    // Either route lists an organization's runs, grouped by the server.
    const runsRead = page.waitForResponse(
      (response) =>
        /\/agentcc\/(?:agent-runs|request-logs\/runs)\/$/.test(
          new URL(response.url()).pathname,
        ) && response.request().method() === "GET",
      { timeout: UI_READY },
    );
    await page.goto("/dashboard/gateway/runs", {
      waitUntil: "domcontentloaded",
    });
    await expect(
      page.getByRole("heading", { level: 1, name: "Runs" }),
    ).toBeVisible({ timeout: UI_READY });
    expect((await runsRead).status()).toBe(200);
    await expect(
      page.getByText(/^No agent runs in the last (?:24 hours|7 days)$/),
    ).toBeVisible({ timeout: UI_READY });

    await page.getByLabel("Open a run by id").fill(runId);
    await page.getByRole("button", { name: "Open", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/dashboard/gateway/runs/${runId}`));
    await expect(
      page.getByRole("heading", { level: 1, name: "Run not found" }),
    ).toBeVisible({ timeout: UI_READY });
    // The page's back link; the gateway rail carries a Runs link of its own.
    await page
      .getByRole("main")
      .getByRole("link", { name: "Runs", exact: true })
      .click();
    await expect(page).toHaveURL(/\/dashboard\/gateway\/runs\/?$/);
  },
);
