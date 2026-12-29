import type { Locator, Page } from "@playwright/test";
import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

// Pinned from AddProviderDialog.jsx and hooks/useGatewayConfig.js.
const PROVIDERS_ROUTE = "/dashboard/gateway/providers/config";
const UPDATE_PATH = "/agentcc/gateways/default/update-provider/";
const CONFIG_PATH = "/agentcc/gateways/default/config/";
// Saving permits unresolved hosts (agentcc/services/url_safety.py). Discovery
// must fail for this reserved domain; manual IDs keep the flow fully synthetic.
const SYNTHETIC_UPSTREAM = "https://provider-format.invalid";
const UI_READY = 60_000;

/* Pick an option from an MUI Select. A click that lands while the listbox is
 * still settling can be swallowed: the listbox stays open with the old option
 * selected and the dialog behind it is aria-hidden, so its fields "vanish".
 * Retry open-and-pick as a unit until the listbox has closed. */
async function pick(
  page: Page,
  opener: Locator,
  option: string,
): Promise<void> {
  const listbox = page.getByRole("listbox");
  // Connected presets append "Already connected" inside their MenuItem.
  const optionPattern = new RegExp(
    `^${option.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?:\\s*Already connected)?$`,
  );
  await expect(async () => {
    if (!(await listbox.isVisible())) await opener.click({ timeout: 5_000 });
    await page
      .getByRole("option", { name: optionPattern })
      .click({ timeout: 2_000 });
    await expect(listbox).toBeHidden({ timeout: 2_000 });
  }).toPass({ timeout: UI_READY });
}

interface GatewayConfig {
  result: {
    providers: Record<string, { api_format: string; models: string[] }>;
  };
}

test(
  "GW-E2E-020: named providers save their native API format",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-020",
      area: "gateway",
      userGoal:
        "A user changes named providers without saving a connection under the previous provider’s protocol",
      steps: [
        "open Add Provider and switch from OpenAI to Anthropic, Google and Azure in turn",
        "see the selected native API format, with no incompatible choices",
        "save each provider with a synthetic endpoint, key and unique manually entered model",
        "reopen each saved provider and see the same API format",
        "switch from Anthropic back to OpenAI, then to Custom and choose a format explicitly",
      ],
      backendChecks: [
        "the gateway config API returns each named provider with its native api_format and the unique model entered in the UI",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // Three 300s provider sequences, then the reverse/Custom tail: three picks
    // and format checks (UI_READY each) plus the explicit format choice.
    test.setTimeout(1_320_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    await testInfo.attach("provider-format-organization", {
      body: JSON.stringify({ organizationId: actor.organizationId, suffix }),
      contentType: "application/json",
    });
    await page.goto(PROVIDERS_ROUTE);
    const dialog = page.getByRole("dialog");
    const format = dialog.getByRole("combobox", { name: /^API format/ });
    const openAdvanced = async () => {
      const toggle = dialog.getByRole("button", {
        name: "Advanced connection settings",
      });
      if ((await toggle.getAttribute("aria-expanded")) !== "true") {
        await toggle.click();
      }
    };

    for (const [label, name, formatLabel] of [
      ["Anthropic", "anthropic", "Anthropic"],
      ["Google (Gemini)", "google", "Google"],
      ["Azure OpenAI", "azure", "Azure"],
    ]) {
      await test.step(
        `save and reopen ${name}`,
        async () => {
          const model = `e2e-format-${name}-${suffix}`;
          await page
            .getByRole("button", { name: "Add provider key", exact: true })
            .first()
            .click();
          await pick(
            page,
            dialog.getByRole("combobox", { name: /^Provider/ }),
            label,
          );
          await openAdvanced();
          await expect(format).toHaveText(formatLabel, { timeout: UI_READY });
          // Only single-format presets (Azure) lock API format; Anthropic and Google offer compatible alternatives.
          if (name === "azure") {
            await expect(format).toBeDisabled({ timeout: UI_READY });
          } else {
            await expect(format).toBeEnabled({ timeout: UI_READY });
          }
          await dialog.getByLabel(/^Base URL/).fill(SYNTHETIC_UPSTREAM);
          await dialog
            .getByLabel(/^API key/)
            .fill(`synthetic-format-${suffix}`);
          // Free-solo model input (AddProviderDialog.jsx label="Model ID").
          const models = dialog.getByLabel("Model ID");
          await models.fill(model);
          await models.press("Enter");
          const save = dialog.getByRole("button", {
            name: "Add provider",
            exact: true,
          });
          await expect(save).toBeEnabled({ timeout: UI_READY });
          const saved = page.waitForResponse(
            (response) =>
              response.url().includes(UPDATE_PATH) &&
              response.request().method() === "POST",
            { timeout: UI_READY },
          );
          await save.click();
          expect((await saved).status()).toBe(200);
          await expect(dialog).toBeHidden({ timeout: UI_READY });

          const config = await actor.api.get<GatewayConfig>(CONFIG_PATH);
          expect(config.result.providers[name].api_format).toBe(name);
          expect(config.result.providers[name].models).toEqual([model]);
          await testInfo.attach(`saved-${name}-format`, {
            body: JSON.stringify({
              name,
              api_format: config.result.providers[name].api_format,
              model,
            }),
            contentType: "application/json",
          });

          await page
            .getByRole("button", { name: `Edit provider ${name}`, exact: true })
            .click();
          await openAdvanced();
          await expect(format).toHaveText(formatLabel, { timeout: UI_READY });
          await dialog
            .getByRole("button", { name: "Cancel", exact: true })
            .click();
          await expect(dialog).toBeHidden({ timeout: UI_READY });
        },
        { timeout: 300_000 },
      );
    }

    await page
      .getByRole("button", { name: "Add provider key", exact: true })
      .first()
      .click();
    for (const [label, expected] of [
      ["Anthropic", "Anthropic"],
      ["OpenAI", "OpenAI"],
      ["Custom / Self-hosted", "OpenAI"],
    ]) {
      await pick(
        page,
        dialog.getByRole("combobox", { name: /^Provider/ }),
        label,
      );
      // Switching presets resets Advanced connection settings to collapsed.
      await openAdvanced();
      await expect(format).toHaveText(expected, { timeout: UI_READY });
    }
    await format.click();
    await expect(page.getByRole("option")).toHaveText(
      ["OpenAI", "Anthropic", "Google"],
      { timeout: UI_READY },
    );
    await page.getByRole("option", { name: "Anthropic", exact: true }).click();
    await expect(page.getByRole("listbox")).toBeHidden({ timeout: UI_READY });
    await expect(format).toHaveText("Anthropic", { timeout: UI_READY });
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  },
);
