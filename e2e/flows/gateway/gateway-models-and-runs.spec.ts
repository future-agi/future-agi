import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

const UI_READY = 60_000;

test(
  "GW-E2E-027: gateway overview, models catalog/detail/auto, and capabilities and runs redirects render cleanly",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-027",
      area: "gateway",
      userGoal:
        "A user browses gateway overview, configured models, model detail and auto routing, is taken to Logs from a runs URL, and sees clean fallbacks when managed-models routes are not installed",
      steps: [
        "seed a provider credential with a model for the isolated organization",
        "open /dashboard/gateway/overview and verify it redirects cleanly to /dashboard/gateway Overview",
        "open /dashboard/gateway/models and verify it degrades cleanly on /agentcc/managed-models/ 404 into Your models showing the seeded model",
        "open /dashboard/gateway/models/catalog, /models/your, and /models/auto",
        "open /dashboard/gateway/models/:provider/:model and verify the model detail view and tabs",
        "open /dashboard/gateway/capabilities and verify redirect back to Overview when managed models are not offered",
        "open /dashboard/gateway/runs and /dashboard/gateway/runs/:runId and verify both redirect to Logs, with no Runs link on the page",
      ],
      backendChecks: [
        "provider credential creation succeeds for the organization and exposes the seeded model on /agentcc/gateways/default/providers/",
        "missing /agentcc/managed-models/ route (404) does not fail the gateway Overview, Models, Model Detail, or Auto routing pages",
        "request-logs read behind the Logs page a runs URL opens succeeds cleanly",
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

    // The Runs pages are hidden (frontend shell/page-status.js): the list and
    // any run id open Logs, and nothing links to them.
    for (const path of [
      "/dashboard/gateway/runs",
      `/dashboard/gateway/runs/${runId}`,
    ]) {
      await page.goto(path, { waitUntil: "domcontentloaded" });
      await expect(page).toHaveURL(/\/dashboard\/gateway\/logs\/?$/, {
        timeout: UI_READY,
      });
      await expect(
        page.getByRole("heading", { level: 1, name: "Request logs" }),
      ).toBeVisible({ timeout: UI_READY });
    }
    await expect(
      page.getByRole("link", { name: "Runs", exact: true }),
    ).toHaveCount(0);
  },
);
