import type { Page } from "@playwright/test";
import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { seedHarnessEnvironment } from "../../lib/simulate-seed";
import { captureEvidenceShot, collapseBuilderRailForEvidence, prepareEvidenceViewport } from "./scenarios-evidence";

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. Add the minted tag to only the first refund instead of both: simulate_harness_scenario_tags holds 1 row, not 2.
// 2. Skip confirming bulk must-pass: scenarios list API and draft simulate_harness_suite_version report must_pass=false on the refund scenarios.
// 3. Skip confirming bulk validate: validate response body is not recorded with state validating/unavailable.
// 4. Skip confirming bulk archive on the lookup scenarios: simulate_hosted_harness_scenario.archived_at stays NULL for them.

const UI_READY = 60_000;
// Endpoints pinned from futureagi/simulate/urls.py and views/harness_environment.py.
const ENVIRONMENTS = "/simulate/api/harness-environments";
const jobsScenariosPath = (envId: string) => `/simulate/api/harness-jobs/${envId}/scenarios/`;
// Copy pinned from SelectionBar.jsx, OrganiseMenu.tsx, BulkTagMenu.jsx, BulkActionConfirmDialog.tsx, ScenariosStep.jsx.
const openRow = (name: string) => `Open ${name}`;
const ORGANISE = "Organise";

// The list can refresh after a bulk action and re-render a row between the click and
// the checked state, so each try finds the row again; then the bar's exact count.
async function selectRows(page: Page, keys: string[]) {
  for (const key of keys) {
    await expect(async () => {
      const box = page.getByRole("row", { name: openRow(key) }).getByRole("checkbox");
      await box.check({ timeout: 5_000 });
      await expect(box).toBeChecked({ timeout: 2_000 });
    }).toPass({ timeout: UI_READY });
  }
  const selected = `${keys.length} scenarios selected`;
  await expect(page.getByText(selected, { exact: true })).toBeVisible({ timeout: UI_READY });
}
const NEW_TAG = "Type a new tag and press Enter";
// Tables pinned from futureagi/simulate/models/harness_scenario_tags.py, harness_versioning.py, and hosted_harness.py.
const TAGS_TABLE = "simulate_harness_scenario_tags";
const SCENARIOS_TABLE = "simulate_hosted_harness_scenario";
const SUITE_VERSION_TABLE = "simulate_harness_suite_version";

interface ScenarioRowApi {
  scenario_key: string;
  tags: string[];
  lifecycle: { state: string; must_pass: boolean };
}
interface ScenarioListApi {
  results: ScenarioRowApi[];
}
interface ValidateResponseApi {
  state: "validating" | "ready" | "unavailable";
  job_id?: string | null;
}
type TagDbRow = { scenario_key: string; tags: string[] };
type ArchivedDbRow = { scenario_key: string; archived: boolean };
type DraftScenarioDoc = { scenario_key?: string; name?: string; must_pass?: boolean };
type DraftVersionRow = { documents: { scenarios: DraftScenarioDoc[] } };

test(
  "SIM-E2E-057: a person selects scenarios and drives Organise bulk Tag, Must-pass, Validate, and Archive with confirm counts and command copy",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-057",
      area: "simulate",
      userGoal:
        "A QA engineer selects multiple scenarios and applies bulk Tag, Must-pass, Validate, and Archive actions through the unified Organise menu with explicit confirmation dialogs",
      steps: [
        "seed a built, versioned environment with two refund and two lookup scenarios",
        "open Scenarios tab, select both refund scenarios, and open the Organise menu",
        "tag both refund scenarios with a minted tag via Organise → Tag…",
        "mark both refund scenarios must-pass via the SelectionBar Must pass button and confirm the count + Copy as command dialog",
        "trigger bulk validation on both refund scenarios via Organise → Validate and confirm the validation response payload",
        "select both lookup scenarios and archive them via Organise → Archive (POST scenarios/archive/)",
      ],
      backendChecks: [
        "simulate_harness_scenario_tags holds the minted tag on exactly the two refund scenarios and GET scenario-tags returns exactly [tag]",
        "scenarios list API and Postgres draft simulate_harness_suite_version report must_pass=true on both refund scenarios and must_pass=false on archived lookup scenarios",
        "POST scenarios/validate/ returns a valid HarnessScenarioValidateResponseSerializer payload (state validating with job_id, ready, or unavailable)",
        "simulate_hosted_harness_scenario marks exactly the two lookup scenarios archived while the two refund scenarios stay active",
      ],
      browserChecks: [
        "SelectionBar displays exact selected count (2 scenarios selected) and Organise menu lists Add to suite, Tag, Validate, Promote, and Archive",
        "bulk confirm dialog shows the exact count and a Copy as command button",
        "minted tag chips render only on the two refund rows",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Seeding (60s) + six UI_READY browser steps + API/PG assertions.
    test.setTimeout(480_000);
    await prepareEvidenceViewport(page);

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      editableScenarios: true,
      refunds: 2,
      lookups: 2,
      useCases: { "@0": "Process refund request", "@1": "Process refund request", "@2": "Check order status", "@3": "Check order status" },
    });
    const [refundA, refundB] = seed.refundKeys;
    const [lookupA, lookupB] = seed.lookupKeys;
    const mintedTag = `e2e-org-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    await testInfo.attach("seeded", { contentType: "application/json", body: JSON.stringify(seed) });
    await testInfo.attach("minted", { contentType: "application/json", body: JSON.stringify({ mintedTag }) });

    await test.step("ui: select both refund scenarios and open Organise menu", async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=scenarios`);
      await expect(page.getByRole("row", { name: openRow(refundA) })).toBeVisible({ timeout: UI_READY });
      await collapseBuilderRailForEvidence(page);
      await selectRows(page, [refundA, refundB]);
      await page.getByRole("button", { name: ORGANISE, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByRole("menuitem", { name: "Tag…", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("menuitem", { name: "Add to suite…", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("menuitem", { name: "Validate", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("menuitem", { name: "Promote to regression", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("menuitem", { name: "Archive", exact: true })).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "05-selection-and-organise.png");
    }, { timeout: UI_READY });

    await test.step("ui: bulk tag both refund scenarios via Organise → Tag…", async () => {
      await page.getByRole("menuitem", { name: "Tag…", exact: true }).click({ timeout: UI_READY });
      const tagWrite = page.waitForResponse(
        (response) => response.url().includes(`${ENVIRONMENTS}/${seed.environmentId}/scenario-tags/`) && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      const input = page.getByPlaceholder(NEW_TAG);
      await input.fill(mintedTag, { timeout: UI_READY });
      await input.press("Enter", { timeout: UI_READY });
      expect((await tagWrite).status()).toBe(200);

      for (const key of [refundA, refundB]) {
        await expect(page.getByRole("row", { name: openRow(key) }).getByText(mintedTag, { exact: true }))
          .toBeVisible({ timeout: UI_READY });
      }
      for (const key of [lookupA, lookupB]) {
        await expect(page.getByRole("row", { name: openRow(key) }).getByText(mintedTag, { exact: true }))
          .toHaveCount(0, { timeout: UI_READY });
      }
    }, { timeout: UI_READY });

    await test.step("ui: bulk Mark as must-pass via Organise confirm dialog with Copy as command", async () => {
      // BulkTagMenu clears selection on completion (ScenariosStep onDone), so re-select both refund rows.
      await selectRows(page, [refundA, refundB]);
      await page.getByRole("button", { name: "Must pass", exact: true }).click({ timeout: UI_READY });
      const dialog = page.getByRole("dialog");
      await expect(dialog.getByText("Mark 2 scenarios as must-pass?", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(dialog.getByRole("button", { name: "Copy as command", exact: true })).toBeVisible({ timeout: UI_READY });
      const amendDone = page.waitForResponse(
        (response) => response.url().includes("/scenarios/amend/") && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await dialog.getByRole("button", { name: "Mark must-pass · 2", exact: true }).click({ timeout: UI_READY });
      expect((await amendDone).status()).toBe(200);
    }, { timeout: UI_READY });

    let validateStatus = 0;
    let validateBody: ValidateResponseApi | null = null;
    await test.step("ui: bulk Validate via Organise confirm dialog", async () => {
      await selectRows(page, [refundA, refundB]);
      await page.getByRole("button", { name: ORGANISE, exact: true }).click({ timeout: UI_READY });
      await page.getByRole("menuitem", { name: "Validate", exact: true }).click({ timeout: UI_READY });
      const dialog = page.getByRole("dialog");
      await expect(dialog.getByText("Validate 2 scenarios?", { exact: true })).toBeVisible({ timeout: UI_READY });
      const validateDone = page.waitForResponse(
        (response) => response.url().includes(`${ENVIRONMENTS}/${seed.environmentId}/scenarios/validate/`) && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await dialog.getByRole("button", { name: "Validate · 2", exact: true }).click({ timeout: UI_READY });
      const validateRes = await validateDone;
      validateStatus = validateRes.status();
      validateBody = (await validateRes.json()) as ValidateResponseApi;
    }, { timeout: UI_READY });

    await test.step("ui: bulk Archive both lookup scenarios via Organise → Archive…", async () => {
      await selectRows(page, [lookupA, lookupB]);
      await page.getByRole("button", { name: ORGANISE, exact: true }).click({ timeout: UI_READY });
      await page.getByRole("menuitem", { name: "Archive", exact: true }).click({ timeout: UI_READY });
      const dialog = page.getByRole("dialog");
      await expect(dialog.getByRole("button", { name: "Copy as command", exact: true })).toBeVisible({ timeout: UI_READY });
      const archiveDone = page.waitForResponse(
        (response) => response.url().includes(`${ENVIRONMENTS}/${seed.environmentId}/scenarios/archive/`) && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await dialog.getByRole("button", { name: "Archive · 2", exact: true }).click({ timeout: UI_READY });
      expect((await archiveDone).status()).toBe(200);
    }, { timeout: UI_READY });

    await test.step("storage + api: tags, must_pass, validate payload, and archived rows match exact minted sets", async () => {
      // Check 1 (Storage + API tags)
      const tagRows = await probe.pg<TagDbRow>(
        `SELECT scenario_key, tags FROM ${TAGS_TABLE} WHERE environment_id = $1 AND deleted = false ORDER BY scenario_key`,
        [seed.environmentId],
      );
      expect(tagRows).toEqual(
        [refundA, refundB].sort().map((scenario_key) => ({ scenario_key, tags: [mintedTag] })),
      );
      const envTags = await actor.api.get<{ tags: string[] }>(`${ENVIRONMENTS}/${seed.environmentId}/scenario-tags/`);
      expect(envTags.tags).toEqual([mintedTag]);

      // Check 2 (API + PG draft must_pass)
      const activeList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        limit: 25,
      });
      expect(activeList.results.map((row) => row.scenario_key).sort()).toEqual([refundA, refundB].sort());
      expect(activeList.results.every((row) => row.lifecycle.must_pass)).toBe(true);

      const archivedList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        lifecycle: "archived",
        limit: 25,
      });
      expect(archivedList.results.map((row) => row.scenario_key).sort()).toEqual([lookupA, lookupB].sort());
      expect(archivedList.results.every((row) => row.lifecycle.must_pass === false)).toBe(true);

      const drafts = await probe.pg<DraftVersionRow>(
        `SELECT documents FROM ${SUITE_VERSION_TABLE}
          WHERE job_id = $1 AND status = 'draft' AND deleted = false
          ORDER BY updated_at DESC LIMIT 1`,
        [seed.environmentId],
      );
      expect(drafts).toHaveLength(1);
      expect(Array.isArray(drafts[0].documents.scenarios)).toBe(true);
      const draftMustPassKeys = drafts[0].documents.scenarios
        .filter((doc) => doc.must_pass === true)
        .map((doc) => doc.scenario_key || doc.name)
        .sort();
      expect(draftMustPassKeys).toEqual([refundA, refundB].sort());

      // Check 3 (Bulk validate response payload)
      expect(validateBody).not.toBeNull();
      if (validateStatus === 202) {
        expect(validateBody!.state).toBe("validating");
        expect(Boolean(validateBody!.job_id)).toBe(true);
      } else {
        expect(validateStatus).toBe(200);
        expect(["ready", "unavailable"]).toContain(validateBody!.state);
      }

      // Check 4 (Storage archived rows)
      const archivedRows = await probe.pg<ArchivedDbRow>(
        `SELECT scenario_key, (archived_at IS NOT NULL) AS archived
           FROM ${SCENARIOS_TABLE}
          WHERE job_id = $1
          ORDER BY scenario_key`,
        [seed.environmentId],
      );
      const expectedArchived = [
        { scenario_key: refundA, archived: false },
        { scenario_key: refundB, archived: false },
        { scenario_key: lookupA, archived: true },
        { scenario_key: lookupB, archived: true },
      ].sort((a, b) => a.scenario_key.localeCompare(b.scenario_key));
      expect(archivedRows).toEqual(expectedArchived);
    });
  },
);
