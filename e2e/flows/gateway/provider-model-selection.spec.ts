import type { Page, Request } from "@playwright/test";
import { test, expect } from "../../lib/fixtures";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";

// Pinned facts:
// - Provider model discovery is disabled at launch (providerDiscovery.js
//   PROVIDER_MODEL_DISCOVERY_ENABLED = false). Add accepts manual model IDs via
//   the Model ID input + Add model button or Enter without calling fetch_models;
//   Edit hydrates saved models from POST /agentcc/provider-credentials/fetch_models/
//   with { provider_name, saved_models_only: true } (never probing upstream).
// - Add and Edit both save through POST /agentcc/gateways/default/update-provider/
//   (AddProviderDialog.jsx handleSave), and the gateway config API returns
//   result.providers[name].models from models_list (agentcc/views/gateway.py config).
// - The `.invalid` base URL never resolves, which ensure_provider_base_url_allowed
//   accepts on save, so nothing outside the stack is contacted.
const UI_READY = 60_000;
const FETCH_MODELS = "/agentcc/provider-credentials/fetch_models/";
const UPDATE_PROVIDER = "/agentcc/gateways/default/update-provider/";
const GATEWAY_CONFIG = "/agentcc/gateways/default/config/";

interface GatewayConfigResponse {
  result: { providers: Record<string, { models?: string[] }> };
}

test(
  "GW-E2E-024: Add/Edit Provider saves only the models the user picked or typed",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-024",
      area: "gateway",
      userGoal:
        "A platform engineer adds and then edits a provider with discovery disabled, and only the model IDs they explicitly committed via Add model or Enter are saved: uncommitted text left on blur is ignored, comma-separated input is trimmed and deduplicated, and Edit hydrates saved models without probing upstream",
      steps: [
        "open Gateway providers and start adding a custom provider with a base URL and API key",
        "verify discovery is disabled and uncommitted text in Model ID is not added when clicking away",
        "commit one trimmed model ID via Add model and a duplicate plus second model ID via comma-separated Enter",
        "add the provider",
        "edit the provider and verify saved models hydrate via saved_models_only without probing upstream",
        "leave uncommitted text on blur, then explicitly commit a third model ID and save",
        "reopen the provider and see exactly the committed models",
        "in the isolated legacy case, edit only the model list of a provider with stored negative concurrency, then exercise UI validation and backend limit enforcement",
      ],
      backendChecks: [
        "the Add save posts config.models exactly [typedOne, typedTwo] to update-provider (trimmed, deduplicated, uncommitted text absent) and gets 200",
        "the gateway config API returns the added provider with models exactly [typedOne, typedTwo]",
        "Edit hydrates saved models through fetch_models with saved_models_only=true and makes no upstream discovery request",
        "the Edit save posts and persists models exactly [typedOne, typedTwo, typedThree]: update-provider body and gateway config API agree",
        "legacy negative concurrency is read without mutation, omitted on UI edit so saving is unblocked (resetting to default 100 in PG and gateway), UI blocks 0 and negatives client-side, and backend API rejects -5 with 400 while persisting explicit 0 as inherited",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // Seven UI_READY waits = 420 s, plus 30 s headroom for navigation and config reads.
    test.setTimeout(450_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const providerName = `e2e-gw12-${suffix}`;
    const baseUrl = `https://e2e-gw12-${suffix}.invalid`;
    const apiKey = `e2e-key-${suffix}`;
    const uncommittedAdd = `e2e-gw12-uncommitted-add-${suffix}`;
    const uncommittedEdit = `e2e-gw12-uncommitted-edit-${suffix}`;
    const typedOne = `e2e-gw12-typed-one-${suffix}`;
    const typedTwo = `e2e-gw12-typed-two-${suffix}`;
    const typedThree = `e2e-gw12-typed-three-${suffix}`;
    await testInfo.attach("minted-names", {
      contentType: "application/json",
      body: JSON.stringify({
        organizationId: actor.organizationId,
        providerName,
        baseUrl,
        uncommittedAdd,
        uncommittedEdit,
        typedOne,
        typedTwo,
        typedThree,
      }),
    });

    const fetchModelRequests: Record<string, unknown>[] = [];
    page.on("request", (req) => {
      if (
        req.method() === "POST" &&
        new URL(req.url()).pathname.endsWith(FETCH_MODELS)
      ) {
        fetchModelRequests.push(req.postDataJSON() as Record<string, unknown>);
      }
    });

    const dialog = page.getByRole("dialog");
    const chips = dialog.locator(".MuiAutocomplete-tag");
    const picker = dialog.getByLabel("Model ID");
    const addModelButton = dialog.getByRole("button", {
      name: "Add model",
      exact: true,
    });
    const baseUrlField = dialog.getByLabel(/^Base URL/);
    const savedProvider = async (p: Page, buttonName: string) => {
      const response = p.waitForResponse(
        (res) =>
          res.url().includes(UPDATE_PROVIDER) &&
          res.request().method() === "POST",
        { timeout: UI_READY },
      );
      await dialog
        .getByRole("button", { name: buttonName, exact: true })
        .click();
      const res = await response;
      expect(res.status()).toBe(200);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      return (res.request() as Request).postDataJSON() as {
        name: string;
        config: { models?: string[] };
      };
    };
    const configModels = async () => {
      const config = await actor.api.get<GatewayConfigResponse>(GATEWAY_CONFIG);
      return config.result.providers[providerName]?.models;
    };

    // Add.
    await page.goto("/dashboard/gateway/providers/config");
    await page.getByRole("button", { name: "Add provider key" }).first().click();
    await expect(
      dialog.getByText("Add provider", { exact: true }).first(),
    ).toBeVisible({ timeout: UI_READY });
    await dialog.getByRole("combobox", { name: /^Provider/ }).click();
    await page.getByRole("option", { name: "Custom / Self-hosted" }).click();
    await dialog.getByLabel(/^Name/).fill(providerName);
    await baseUrlField.fill(baseUrl);
    await dialog.getByLabel(/^API key/).fill(apiKey);
    await expect(
      dialog.getByText(/Provider model discovery is disabled/),
    ).toBeVisible({ timeout: UI_READY });

    // Uncommitted text left on blur must not become a selected model.
    await picker.fill(uncommittedAdd);
    await baseUrlField.click();
    await expect(chips).toHaveCount(0, { timeout: UI_READY });
    await expect(
      dialog.getByRole("button", { name: "Add provider", exact: true }),
    ).toBeDisabled({ timeout: UI_READY });

    // Explicit Add model button trims surrounding spaces.
    await picker.fill(`  ${typedOne}  `);
    await addModelButton.click();
    await expect(chips).toHaveText([typedOne], { timeout: UI_READY });

    // Comma-separated Enter splits, trims and deduplicates.
    await picker.fill(` ${typedOne},  ${typedTwo} `);
    await picker.press("Enter");
    await expect(chips).toHaveText([typedOne, typedTwo], { timeout: UI_READY });

    // Check 1: what the UI sends on Add.
    const added = await savedProvider(page, "Add provider");
    expect(added.name).toBe(providerName);
    expect(added.config.models).toEqual([typedOne, typedTwo]);
    await expect(
      page.getByText(`Provider "${providerName}" added`),
    ).toBeVisible({ timeout: UI_READY });
    // Check 2: what the gateway config API stored.
    expect(await configModels()).toEqual([typedOne, typedTwo]);

    // Edit: hydrates saved models via saved_models_only without upstream discovery.
    const editButton = page.getByRole("button", {
      name: `Edit provider ${providerName}`,
      exact: true,
    });
    await expect(editButton).toBeVisible({ timeout: UI_READY });
    await editButton.click();
    await expect(chips).toHaveText([typedOne, typedTwo], { timeout: UI_READY });

    // Uncommitted text left on blur must not alter saved models.
    await picker.fill(uncommittedEdit);
    await baseUrlField.click();
    await expect(chips).toHaveText([typedOne, typedTwo], { timeout: UI_READY });

    // Explicitly add a third model and save.
    await picker.fill(`  ${typedThree}  `);
    await addModelButton.click();
    await expect(chips).toHaveText([typedOne, typedTwo, typedThree], {
      timeout: UI_READY,
    });
    // Check 3: the Edit save posts and persists the committed models.
    const edited = await savedProvider(page, "Save changes");
    expect(edited.config.models).toEqual([typedOne, typedTwo, typedThree]);
    expect(await configModels()).toEqual([typedOne, typedTwo, typedThree]);

    await editButton.click();
    await expect(chips).toHaveText([typedOne, typedTwo, typedThree], {
      timeout: UI_READY,
    });
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dialog).toBeHidden({ timeout: UI_READY });

    await testInfo.attach("fetch-model-requests", {
      contentType: "application/json",
      body: JSON.stringify(fetchModelRequests),
    });
    expect(fetchModelRequests).toContainEqual(
      expect.objectContaining({
        provider_name: providerName,
        saved_models_only: true,
      }),
    );
    expect(
      fetchModelRequests.every((body) => body.saved_models_only === true),
    ).toBe(true);
  },
);

// The managed stack's generated gateway admin token (bin/e2e).
const LOCAL_FIXTURE_TOKEN = E2E.gatewayAdminToken;

// A companion case of the existing catalog entry, not a second @flow ID.
test("GW-E2E-024: model-only edit of stored negative concurrency preserves inheritance", async ({
  page,
  actor,
  probe,
}, testInfo) => {
  // 6 × 60s UI stages, 6 × 30s storage/sync polls, 120s setup and cleanup.
  test.setTimeout(660_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const name = `e2e-gw24l-${suffix}`;
  const baseUrl = `https://${name}.invalid`;
  const first = `initial-${suffix}`,
    second = `extra-${suffix}`;
  const models = [first, second];
  const scope = [actor.organizationId, name];
  const where =
    "organization_id = $1 AND provider_name = $2 AND deleted = false";
  const table = "agentcc_provider_credential"; // AgentccProviderCredential.Meta.db_table
  type Limits = {
    max_concurrent?: number;
    timeout?: number;
    default_timeout?: number;
    models?: string[];
  };
  const readPG = () =>
    probe.pg<{ limit: number; timeout: number; models: string[] }>(
      `SELECT max_concurrent AS limit, default_timeout_seconds AS timeout, models_list AS models FROM ${table} WHERE ${where}`,
      scope,
    );
  const readConfig = async () =>
    (
      await actor.api.get<{ result: { providers: Record<string, Limits> } }>(
        GATEWAY_CONFIG,
      )
    ).result.providers[name];
  const reload = async () =>
    expect(
      (
        await actor.api.post<{ result: { gateway_synced: boolean } }>(
          "/agentcc/gateways/default/reload/",
          {},
        )
      ).result.gateway_synced,
    ).toBe(true);
  // Same managed fixture as key-guardrail-policy.spec.ts. Use native fetch so a
  // Playwright failure trace cannot capture the admin header or full org list.
  const tenant = async () => {
    const res = await fetch(new URL("/-/orgs/configs", E2E.gatewayUrl), {
      headers: { Authorization: `Bearer ${LOCAL_FIXTURE_TOKEN}` },
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
    expect(res.status).toBe(200);
    const data = (await res.json()) as {
      data: Record<string, { providers?: Record<string, Limits> }>;
    };
    const provider = data.data[actor.organizationId]?.providers?.[name];
    return provider
      ? {
          limit: provider.max_concurrent ?? null,
          timeout: provider.timeout,
          models: provider.models,
        }
      : null;
  };
  const receipt = (label: string, value: unknown) =>
    testInfo.attach(label, {
      contentType: "application/json",
      body: JSON.stringify(value),
    });
  const checkState = async (
    limit: number,
    expectedModels: string[],
    label: string,
  ) => {
    const expectedPG = [{ limit, timeout: 60, models: expectedModels }];
    const expectedTenant = {
      limit: limit === 0 ? null : limit,
      timeout: 60,
      models: expectedModels,
    };
    // PG + pushed state from actual reads, one bounded poll per transition.
    const snapshot = async () => ({
      pg: await readPG(),
      tenant: await tenant(),
    });
    let last: Awaited<ReturnType<typeof snapshot>> | undefined;
    await expect
      .poll(async () => (last = await snapshot()), { timeout: 30_000 })
      .toEqual({ pg: expectedPG, tenant: expectedTenant });
    await receipt(label, last);
  };
  const dialog = page.getByRole("dialog");
  const chips = dialog.locator(".MuiAutocomplete-tag");
  const openAdvanced = async () => {
    const toggle = dialog.getByRole("button", {
      name: "Advanced connection settings",
    });
    if ((await toggle.getAttribute("aria-expanded")) !== "true") {
      await toggle.click();
    }
  };
  const edit = async (expectedModels: string[]) => {
    await page
      .getByRole("button", { name: `Edit provider ${name}`, exact: true })
      .click({ timeout: UI_READY });
    await expect(chips).toHaveText(expectedModels, { timeout: UI_READY });
    await openAdvanced();
  };
  const field = dialog.getByLabel("Max concurrent");
  const picker = dialog.getByLabel("Model ID");
  const save = async (
    button: string,
    expectedWireLimit: number | null,
    expectedModels: string[],
    keyboard = false,
  ) => {
    const submit = dialog.getByRole("button", { name: button, exact: true });
    const [r] = await Promise.all([
      page.waitForResponse(
        (res) =>
          new URL(res.url()).pathname.endsWith(UPDATE_PROVIDER) &&
          res.request().method() === "POST",
        { timeout: UI_READY },
      ),
      keyboard ? submit.press("Enter") : submit.click(),
    ]);
    const wire = r.request().postDataJSON() as { name: string; config: Limits };
    const safe = {
      name: wire.name,
      limit: wire.config.max_concurrent ?? null,
      timeout: wire.config.default_timeout,
      models: wire.config.models,
      status: r.status(),
    };
    await receipt(`save-${expectedWireLimit ?? "omitted"}-${r.status()}`, safe);
    expect(safe).toEqual({
      name,
      limit: expectedWireLimit,
      timeout: 60,
      models: expectedModels,
      status: 200,
    });
    expect((await r.json()).result.gateway_synced).toBe(true);
    await expect(dialog).toBeHidden({ timeout: UI_READY });
  };

  try {
    await test.step(
      "Add a scoped provider at seven",
      async () => {
        await page.goto("/dashboard/gateway/providers/config");
        await page
          .getByRole("button", { name: "Add provider key" })
          .first()
          .click();
        await dialog.getByRole("combobox", { name: /^Provider/ }).click();
        await page
          .getByRole("option", { name: "Custom / Self-hosted" })
          .click();
        await dialog.getByLabel(/^Name/).fill(name);
        await dialog.getByLabel(/^Base URL/).fill(baseUrl);
        await dialog.getByLabel(/^API key/).fill(`synthetic-${suffix}`);
        await picker.fill(first);
        await picker.press("Enter");
        await expect(chips).toHaveText([first], { timeout: UI_READY });
        await openAdvanced();
        await dialog.getByLabel("Timeout").fill("60");
        await field.fill("7");
        await save("Add provider", 7, [first]);
      },
      { timeout: UI_READY },
    );
    await checkState(7, [first], "positive-create");
    const seeded = await probe.pg<{ id: string; max_concurrent: number }>(
      `UPDATE ${table} SET max_concurrent = -1 WHERE ${where} RETURNING id,max_concurrent`,
      scope,
    );
    expect(seeded).toHaveLength(1);
    expect(seeded[0].max_concurrent).toBe(-1);
    await receipt("legacy-id", {
      org: actor.organizationId,
      provider: name,
      ...seeded[0],
    });
    await reload();
    await checkState(-1, [first], "legacy-reloaded");
    expect((await readConfig()).max_concurrent).toBe(-1);
    expect((await readPG())[0].limit).toBe(-1);
    await test.step(
      "Save the actual model-only edit",
      async () => {
        await page.reload();
        await edit([first]);
        // Legacy non-positive concurrency hydrates blank so saving is not blocked
        // (AddProviderDialog.jsx:630-639); omitting max_concurrent applies the backend default 100.
        await expect(field).toHaveValue("");
        await picker.fill(second);
        await picker.press("Enter");
        await expect(chips).toHaveText(models, { timeout: UI_READY });
        await save("Save changes", null, models);
      },
      { timeout: UI_READY },
    );
    await checkState(100, models, "legacy-saved");
    expect(await readConfig()).toMatchObject({
      max_concurrent: 100,
      default_timeout: 60,
      models,
    });
    await test.step(
      "Reopen default; establish nine before rejection",
      async () => {
        await edit(models);
        await expect(field).toHaveValue("100");
        await field.fill("9");
        await save("Save changes", 9, models);
      },
      { timeout: UI_READY },
    );
    await checkState(9, models, "positive-before-rejection");
    await test.step(
      "Negative and zero UI inputs are blocked client-side without changing nine",
      async () => {
        await edit(models);
        for (const bad of ["-5", "0"]) {
          await field.fill(bad);
          await dialog
            .getByRole("button", { name: "Save changes", exact: true })
            .click();
          await expect(
            dialog
              .getByText(
                `Max concurrent must be a whole number of at least 1 (got "${bad}")`,
              )
              .first(),
          ).toBeVisible({ timeout: UI_READY });
          await expect(dialog).toBeVisible();
        }
      },
      { timeout: UI_READY },
    );
    await checkState(9, models, "still-nine");
    await test.step(
      "Clearing back to gateway default persists via keyboard activation",
      async () => {
        await field.fill("");
        await save("Save changes", null, models, true);
      },
      { timeout: UI_READY },
    );
    await checkState(100, models, "cleared-default");

    // Backend API validation: negative concurrency returns a field-specific 400
    // without changing stored state, while explicit zero persists as inherited.
    const rejected = await actor.api.request<{
      details: Record<string, string[]>;
    }>("post", UPDATE_PROVIDER, {
      data: {
        name,
        config: {
          base_url: baseUrl,
          api_format: "openai",
          api_path_prefix: "/v1",
          models,
          default_timeout: 60,
          max_concurrent: -5,
        },
      },
    });
    expect(rejected.status).toBe(400);
    expect(rejected.body.details).toEqual({
      config: ["max_concurrent: Must be greater than or equal to zero."],
    });
    await checkState(100, models, "unchanged-after-api-reject");

    const explicitZero = await actor.api.request<{
      result: { gateway_synced: boolean };
    }>("post", UPDATE_PROVIDER, {
      data: {
        name,
        config: {
          base_url: baseUrl,
          api_format: "openai",
          api_path_prefix: "/v1",
          models,
          default_timeout: 60,
          max_concurrent: 0,
        },
      },
    });
    expect(explicitZero.status).toBe(200);
    expect(explicitZero.body.result.gateway_synced).toBe(true);
    await checkState(0, models, "explicit-zero");
  } finally {
    if ((await readPG()).length) {
      const result = await actor.api.request(
        "post",
        "/agentcc/gateways/default/remove-provider/",
        { data: { name } },
      );
      if (result.status !== 200)
        await probe.pg(
          `UPDATE ${table} SET deleted = true, deleted_at = now() WHERE ${where}`,
          scope,
        );
    }
    await reload();
    expect(await readPG()).toEqual([]);
    expect(await tenant()).toBeNull();
  }
});
