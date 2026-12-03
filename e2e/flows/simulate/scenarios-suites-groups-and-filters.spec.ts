import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { seedHarnessEnvironment } from "../../lib/simulate-seed";
import { captureEvidenceShot, collapseBuilderRailForEvidence, prepareEvidenceViewport } from "./scenarios-evidence";

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. Seed the suite with only refundA instead of [refundA, refundB]: simulate_harness_named_suite_member holds 1 key, not 2.
// 2. Query GET .../scenarios/ without ?named_suite_id=: list returns all 4 scenarios instead of the exact 2 suite members.
// 3. Skip renaming the suite in Tags & suites manager: simulate_harness_named_suite stays at version=1 and the original name.

const UI_READY = 60_000;
// Endpoints pinned from futureagi/simulate/urls.py, views/harness_named_suites.py, views/harness_environment.py.
const namedSuitesPath = (envId: string) => `/simulate/api/harness-environments/${envId}/named-suites/`;
const jobsScenariosPath = (envId: string) => `/simulate/api/harness-jobs/${envId}/scenarios/`;
// Copy pinned from GroupsBar.tsx, TagsAndSuitesDrawer.tsx, BulkSuitePopover.tsx, DisplayPanel.jsx, ScenariosStep.jsx.
const openRow = (name: string) => `Open ${name}`;
// Tables pinned from futureagi/simulate/models/harness_named_suites.py.
const NAMED_SUITE_TABLE = "simulate_harness_named_suite";
const NAMED_SUITE_MEMBER_TABLE = "simulate_harness_named_suite_member";

interface NamedSuiteApi {
  id: string;
  name: string;
  version: number;
  scenario_keys: string[];
  revs: Record<string, { revision: number | null; digest: string; suite_version_id: string | null; behind_latest: boolean }>;
}
interface NamedSuiteListApi {
  suites: NamedSuiteApi[];
}
interface ScenarioListApi {
  count: number;
  results: { scenario_key: string; named_suites: { id: string; name: string; version: number; behind_latest: boolean }[] }[];
  groupings: { value: string; label: string }[];
}
type SuiteDbRow = { id: string; name: string; version: number };
type SuiteMemberDbRow = { scenario_key: string; pinned_digest: string };

test(
  "SIM-E2E-058: a person creates a versioned suite in GroupsBar, narrows the list to it, manages it in Tags & suites, and checks Filter and Group-by options",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-058",
      area: "simulate",
      userGoal:
        "A release owner creates a versioned named suite pinned at scenario revisions, filters the Scenarios table via GroupsBar, updates the suite in Tags & suites, and verifies Filter and Group-by dimensions",
      steps: [
        "seed a built, versioned environment with two refund and two lookup scenarios across two provenance batches",
        "open Scenarios tab, tick both refund scenarios, and create a minted versioned suite via Organise → Suite…",
        "click the new suite pill in GroupsBar and verify the table narrows to exactly the two refund scenarios",
        "open Tags & suites manager, rename the suite so its version increments to v2, and confirm the drawer closes cleanly",
        "open the Filter panel and Display → Group by dropdown to verify Suite, Quality review, Must pass, Persona, Source, Added by, and Batch controls",
        "verify GET scenarios/?named_suite_id=<id>, GET named-suites/, server groupings, and Postgres pinned member digests",
      ],
      backendChecks: [
        "simulate_harness_named_suite stores the renamed suite at version 2 scoped to the environment, and simulate_harness_named_suite_member stores exact pinned keys with non-empty digests",
        "GET harness-jobs/<env>/scenarios/?named_suite_id=<id> returns exactly the two refund scenarios and no lookup scenarios",
        "GET harness-jobs/<env>/scenarios/ exposes suite, tag, batch, persona, source, and added_by in server groupings",
      ],
      browserChecks: [
        "GroupsBar shows All · 4 and the minted suite pill with v1 · 2, then filters the visible rows to exactly the two refund scenarios",
        "Tags & suites manager renames the suite and displays the incremented version v2",
        "Filter panel lists Suite, Quality review, and Must pass; Display Group by lists Persona, Source, Added by, Suite, Tag, and Batch",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(420_000);
    await prepareEvidenceViewport(page);

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 2,
      useCases: { "@0": "Process refund request", "@1": "Process refund request", "@2": "Check order status", "@3": "Check order status" },
      batches: [
        { source: "derived", label: "Built from agent", keys: ["@0", "@1"], minutesAgo: 60 },
        { source: "manual", label: "Added by hand", keys: ["@2", "@3"], minutesAgo: 15 },
      ],
    });
    const [refundA, refundB] = seed.refundKeys;
    const [lookupA, lookupB] = seed.lookupKeys;
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const suiteName = `e2e-suite-${suffix}`;
    const renamedSuite = `e2e-suite-v2-${suffix}`;
    await testInfo.attach("seeded", { contentType: "application/json", body: JSON.stringify(seed) });
    await testInfo.attach("minted", { contentType: "application/json", body: JSON.stringify({ suiteName, renamedSuite }) });

    let suiteId = "";
    await test.step("ui: select refund scenarios and create a versioned suite via Organise → Suite…", async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=scenarios`);
      const suitesBar = page.getByTestId("scenarios-suites-bar");
      await expect(suitesBar).toBeVisible({ timeout: UI_READY });
      await expect(suitesBar.getByRole("button", { name: /^All scenarios\s*4$/ })).toBeVisible({ timeout: UI_READY });
      await collapseBuilderRailForEvidence(page);

      for (const key of [refundA, refundB]) {
        await page.getByRole("row", { name: openRow(key) }).getByRole("checkbox").check({ timeout: UI_READY });
      }
      await page.getByRole("button", { name: "Organise", exact: true }).click({ timeout: UI_READY });
      await page.getByRole("menuitem", { name: "Add to suite…", exact: true }).click({ timeout: UI_READY });
      const suiteInput = page.getByPlaceholder("Refund release gate");
      await suiteInput.fill(suiteName, { timeout: UI_READY });
      // Wait for MUI Popover transition to finish (opacity 1) before evidence capture.
      await page.waitForTimeout(300);
      await captureEvidenceShot(page, "06-organise-add-to-suite.png");
      const created = page.waitForResponse(
        (response) => response.url().includes(namedSuitesPath(seed.environmentId)) && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await suiteInput.press("Enter", { timeout: UI_READY });
      const response = await created;
      expect(response.status()).toBe(201);
      suiteId = ((await response.json()) as NamedSuiteApi).id;
      await expect(suitesBar.getByRole("button", { name: `${suiteName} 2` })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step("ui: filter table by clicking the suite pill in GroupsBar", async () => {
      const suitesBar = page.getByTestId("scenarios-suites-bar");
      const filtered = page.waitForResponse(
        (response) => response.url().includes(`named_suite_id=${suiteId}`) && response.request().method() === "GET",
        { timeout: UI_READY },
      );
      await suitesBar.getByRole("button", { name: `${suiteName} 2` }).click({ timeout: UI_READY });
      expect((await filtered).status()).toBe(200);
      await expect(page.getByRole("row", { name: openRow(refundA) })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(refundB) })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(lookupA) })).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(lookupB) })).toHaveCount(0, { timeout: UI_READY });
      await page.mouse.move(0, 0);
      await expect(page.getByRole("tooltip")).toHaveCount(0, { timeout: UI_READY });
      await captureEvidenceShot(page, "07-suites-bar-active.png");
      await suitesBar.getByRole("button", { name: /^All scenarios\s*4$/ }).click({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step("ui: rename suite in Tags & suites manager and verify Filter + Group by menus", async () => {
      await page.getByRole("button", { name: "Suites", exact: true }).click({ timeout: UI_READY });
      await expect(page.getByRole("tab", { name: /Suites/ })).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "08-suites-and-tags-manager.png");
      await page.getByRole("button", { name: `Rename ${suiteName}`, exact: true }).click({ timeout: UI_READY });
      const nameInput = page.getByLabel("Suite name", { exact: true });
      await nameInput.fill(renamedSuite, { timeout: UI_READY });
      const patched = page.waitForResponse(
        (response) => response.url().includes(`${namedSuitesPath(seed.environmentId)}${suiteId}/`) && response.request().method() === "PATCH",
        { timeout: UI_READY },
      );
      await nameInput.press("Enter", { timeout: UI_READY });
      expect((await patched).status()).toBe(200);
      await expect(page.getByRole("button", { name: `Rename ${renamedSuite}`, exact: true })).toBeVisible({ timeout: UI_READY });
      await page.keyboard.press("Escape");
      await expect(page.getByRole("tab", { name: /Suites/ })).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByTestId("scenarios-suites-bar").getByRole("button", { name: `${renamedSuite} 2` })).toBeVisible({ timeout: UI_READY });

      // Open Filter panel unconditionally and verify Suite, Quality review, and Must pass filter fields.
      await page.getByRole("button", { name: /^Filter/i }).first().click({ timeout: UI_READY });
      await page.getByRole("combobox").first().click({ timeout: UI_READY });
      await expect(page.getByRole("option", { name: "Suite", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("option", { name: "Quality review", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("option", { name: "Must pass", exact: true })).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "09-filter-panel.png");
      await page.keyboard.press("Escape");
      await page.keyboard.press("Escape");

      // Open Display → Group by unconditionally and verify server grouping axes.
      await page.getByRole("button", { name: /^Group by/ }).click({ timeout: UI_READY });
      for (const label of ["Persona", "Source", "Added by", "Suite", "Tag", "Batch"]) {
        await expect(page.getByRole("menuitemradio", { name: label, exact: true })).toBeVisible({ timeout: UI_READY });
      }
      await captureEvidenceShot(page, "10-groupby-menu.png");
      await page.keyboard.press("Escape");
      await page.keyboard.press("Escape");
    }, { timeout: UI_READY });

    await test.step("api + storage: suite v2, pinned digests, ?named_suite_id filter, and groupings match", async () => {
      // Check 1 (Storage)
      const suitesDb = await probe.pg<SuiteDbRow>(
        `SELECT id::text, name, version FROM ${NAMED_SUITE_TABLE} WHERE environment_id = $1 AND deleted = false`,
        [seed.environmentId],
      );
      expect(suitesDb).toEqual([{ id: suiteId, name: renamedSuite, version: 2 }]);

      const membersDb = await probe.pg<SuiteMemberDbRow>(
        `SELECT scenario_key, pinned_digest FROM ${NAMED_SUITE_MEMBER_TABLE} WHERE named_suite_id = $1 AND deleted = false ORDER BY scenario_key`,
        [suiteId],
      );
      expect(membersDb.map((row) => row.scenario_key)).toEqual([refundA, refundB].sort());
      for (const member of membersDb) {
        expect(member.pinned_digest.length).toBeGreaterThan(0);
      }

      // Check 2 (API filtered by named_suite_id)
      const suitesApi = await actor.api.get<NamedSuiteListApi>(namedSuitesPath(seed.environmentId));
      expect(suitesApi.suites.map((suite) => ({ id: suite.id, name: suite.name, version: suite.version })))
        .toEqual([{ id: suiteId, name: renamedSuite, version: 2 }]);

      const filteredList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        limit: 25,
        named_suite_id: suiteId,
      });
      expect(filteredList.results.map((row) => row.scenario_key).sort()).toEqual([refundA, refundB].sort());

      // Check 3 (API groupings)
      const fullList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), { limit: 25 });
      const groupingValues = fullList.groupings.map((item) => item.value);
      expect(groupingValues).toEqual(
        expect.arrayContaining(["suite", "tag", "batch", "persona", "source", "added_by"]),
      );
    });
  },
);
