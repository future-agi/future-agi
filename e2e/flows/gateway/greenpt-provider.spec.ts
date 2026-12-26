import type { Locator, Page } from "@playwright/test";
import { test, expect, signInThroughPage } from "../../lib/page-sign-in";
import { flowAnnotation } from "../../lib/flow-meta";

// Pinned from byok-presets.js (REGISTRY_HOSTS greenpt), AddProviderDialog.jsx
// and hooks/useGatewayConfig.js.
const GREENPT_BASE_URL = "https://api.greenpt.ai";
const GREENPT_PREFIX = "/v1";
const UPDATE_PATH = "/agentcc/gateways/default/update-provider/";
const CONFIG_PATH = "/agentcc/gateways/default/config/";
// Saving permits unresolved hosts (agentcc/services/url_safety.py). Discovery
// fails for this reserved domain, so the synthetic key never reaches the
// vendor and the manually entered model ID is the one saved.
const SYNTHETIC_UPSTREAM = "https://greenpt-provider.invalid";
const UI_READY = 60_000;

/* Pick an option from an MUI Select, retrying open-and-pick as a unit until
 * the listbox has closed (as in provider-format.spec.ts). */
async function pick(page: Page, opener: Locator, option: string): Promise<void> {
  const listbox = page.getByRole("listbox");
  const optionPattern = new RegExp(
    `^${option.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?:\\s*Already connected)?$`,
  );
  await expect(async () => {
    if (!(await listbox.isVisible())) await opener.click({ timeout: 5_000 });
    await page.getByRole("option", { name: optionPattern }).click({ timeout: 2_000 });
    await expect(listbox).toBeHidden({ timeout: 2_000 });
  }).toPass({ timeout: UI_READY });
}

interface GatewayConfig {
  result: {
    providers: Record<
      string,
      { api_format: string; api_path_prefix?: string | null; models: string[] }
    >;
  };
}

test(
  "GW-E2E-021: GreenPT is offered with its OpenAI-compatible preset and saves under its own name",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-021",
      area: "gateway",
      userGoal:
        "A user adds GreenPT as a provider key from the Gateway providers page",
      steps: [
        "sign in through the sign-in page",
        "open AI Gateway from the product switcher, then Providers",
        "open Add provider key and pick GreenPT",
        "see the GreenPT base URL, the /v1 path prefix and the OpenAI API format filled in",
        "save with a synthetic endpoint, key and unique manually entered model",
        "reopen the saved provider and see the same path prefix and format",
      ],
      backendChecks: [
        "the gateway config API returns greenpt with api_format openai, api_path_prefix /v1 and the unique model entered in the UI",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // Sign-in, navigation and about ten UI_READY-budgeted waits.
    test.setTimeout(720_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const model = `e2e-greenpt-${suffix}`;
    await testInfo.attach("greenpt-provider-identity", {
      body: JSON.stringify({ organizationId: actor.organizationId, provider: "greenpt", model }),
      contentType: "application/json",
    });

    await signInThroughPage(page, actor, { timeout: UI_READY });
    await page.getByTestId("omega-product-switcher").click({ timeout: UI_READY });
    await page.getByRole("menuitem", { name: /AI Gateway/i }).click({ timeout: UI_READY });
    await page
      .getByRole("navigation", { name: "AI Gateway" })
      .getByRole("link", { name: "Providers", exact: true })
      .click({ timeout: UI_READY });
    await expect(page).toHaveURL(/\/dashboard\/gateway\/providers\/?$/, { timeout: UI_READY });

    const dialog = page.getByRole("dialog");
    const format = dialog.getByRole("combobox", { name: /^API format/ });
    const prefix = dialog.getByLabel("API path prefix");
    const openAdvanced = async () => {
      const toggle = dialog.getByRole("button", { name: "Advanced connection settings" });
      if ((await toggle.getAttribute("aria-expanded")) !== "true") {
        await toggle.click();
      }
    };

    await page
      .getByRole("button", { name: "Add provider key", exact: true })
      .first()
      .click({ timeout: UI_READY });
    await pick(page, dialog.getByRole("combobox", { name: /^Provider/ }), "GreenPT");
    await openAdvanced();
    await expect(dialog.getByLabel(/^Base URL/)).toHaveValue(GREENPT_BASE_URL, { timeout: UI_READY });
    await expect(prefix).toHaveValue(GREENPT_PREFIX, { timeout: UI_READY });
    // GreenPT speaks only the OpenAI wire format, so the choice is locked.
    await expect(format).toHaveText("OpenAI", { timeout: UI_READY });
    await expect(format).toBeDisabled({ timeout: UI_READY });

    await dialog.getByLabel(/^Base URL/).fill(SYNTHETIC_UPSTREAM);
    await dialog.getByLabel(/^API key/).fill(`synthetic-greenpt-${suffix}`);
    const models = dialog.getByLabel("Model ID");
    await models.fill(model);
    await models.press("Enter");
    const save = dialog.getByRole("button", { name: "Add provider", exact: true });
    await expect(save).toBeEnabled({ timeout: UI_READY });
    const saved = page.waitForResponse(
      (response) =>
        response.url().includes(UPDATE_PATH) && response.request().method() === "POST",
      { timeout: UI_READY },
    );
    await save.click();
    expect((await saved).status()).toBe(200);
    await expect(dialog).toBeHidden({ timeout: UI_READY });

    const config = await actor.api.get<GatewayConfig>(CONFIG_PATH);
    expect(config.result.providers.greenpt).toMatchObject({
      api_format: "openai",
      api_path_prefix: GREENPT_PREFIX,
      models: [model],
    });
    await testInfo.attach("saved-greenpt", {
      body: JSON.stringify(config.result.providers.greenpt),
      contentType: "application/json",
    });

    await page
      .getByRole("button", { name: "Edit provider greenpt", exact: true })
      .click({ timeout: UI_READY });
    await openAdvanced();
    await expect(prefix).toHaveValue(GREENPT_PREFIX, { timeout: UI_READY });
    await expect(format).toHaveText("OpenAI", { timeout: UI_READY });
    await expect(dialog.locator(".MuiAutocomplete-tag")).toHaveText([model], { timeout: UI_READY });
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dialog).toBeHidden({ timeout: UI_READY });
  },
);
