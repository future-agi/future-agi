import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { seedHarnessEnvironment } from "../../lib/simulate-seed";
import { captureEvidenceShot, collapseBuilderRailForEvidence, prepareEvidenceViewport } from "./scenarios-evidence";

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. Seed @0 Run 1 with [failed, failed] instead of [passed, passed]: recent_runs outcome is [failed, failed], not [failed, passed].
// 2. Clear must_pass on @1 before API/storage reads: active list and draft simulate_harness_suite_version fail must_pass=true.
// 3. Restore @2 before storage check: simulate_hosted_harness_scenario.archived_at becomes NULL for @2.

// One browser action first-paint budget (see e2e/README.md "UI_READY").
const UI_READY = 60_000;
// Endpoints pinned from futureagi/simulate/urls.py and views/harness_environment.py.
const jobsScenariosPath = (envId: string) => `/simulate/api/harness-jobs/${envId}/scenarios/`;
// Copy pinned from frontend/.../workspace/scenarios/MustPassButton.tsx, ScenarioRowMenu.tsx, and ScenariosStep.jsx.
const openRow = (name: string) => `Open ${name}`;
const markMustPassLabel = (name: string) => `Mark ${name} as must pass`;
const removeMustPassLabel = (name: string) => `Remove must pass from ${name}`;
const moreActionsLabel = (name: string) => `More actions for ${name}`;
// Tables pinned from futureagi/simulate/models/hosted_harness.py and harness_versioning.py.
const SCENARIOS_TABLE = "simulate_hosted_harness_scenario";
const SUITE_VERSION_TABLE = "simulate_harness_suite_version";

interface RecentRunItem {
  test_execution_id: string;
  outcome: "passed" | "failed" | "flaky" | "inconclusive";
  passed_trials: number;
  failed_trials: number;
  total_trials: number;
  stale: boolean;
}

interface ScenarioRowApi {
  scenario_key: string;
  lifecycle: { state: string; must_pass: boolean };
  recent_runs: RecentRunItem[];
}

interface ScenarioListApi {
  count: number;
  results: ScenarioRowApi[];
  must_pass_summary: {
    total: number;
    not_protected: number;
    failing_now: number;
    not_proved: number;
    unrun: number;
  };
}

type ArchivedDbRow = { scenario_key: string; archived: boolean };
type DraftScenarioDoc = { scenario_key?: string; name?: string; must_pass?: boolean };
type DraftVersionRow = { documents: { scenarios: DraftScenarioDoc[] } };

async function scrollClearOfStickyEdges(locator: import("@playwright/test").Locator) {
  await locator.evaluate((el) => {
    let scroller: HTMLElement | null = el.parentElement;
    while (scroller && scroller.scrollWidth <= scroller.clientWidth + 2) {
      scroller = scroller.parentElement;
    }
    if (!scroller) return;
    const scrollerRect = scroller.getBoundingClientRect();
    const elRect = el.getBoundingClientRect();
    scroller.scrollLeft += elRect.right - (scrollerRect.right - 140);
  });
}

test(
  "SIM-E2E-062: a person reads recent run dots on the Scenarios list, toggles must-pass inline and via the row menu, and archives a scenario",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-062",
      area: "simulate",
      userGoal:
        "A developer inspects per-scenario recent run health, marks critical scenarios as must-pass inline and from the row action menu, and archives an obsolete scenario while watching protection counts update",
      steps: [
        "seed a built, versioned environment with three scenarios and two completed runs (passed/failed on scenario 1, flaky on scenario 2, never run on scenario 3)",
        "open the environment Scenarios tab and verify Recent runs dots appear for scenarios 1 and 2 and stay empty for scenario 3",
        "toggle the inline Must pass shield on scenario 1 and verify it becomes pressed",
        "open the row action menu on scenario 2 to mark it must-pass, verify the must-pass protection summary bar updates, then archive scenario 3 from its row action menu",
        "read active and archived scenarios list APIs plus Postgres scenario and draft suite tables to confirm must-pass, recent_runs, and archived state",
      ],
      backendChecks: [
        "scenarios list API returns exact recent_runs outcomes newest-first (failed then passed for scenario 1, flaky for scenario 2, empty for archived scenario 3)",
        "scenarios list API and Postgres draft simulate_harness_suite_version reflect must_pass=true on scenarios 1 and 2, must_pass=false on archived scenario 3, and matching must_pass_summary counts",
        "simulate_hosted_harness_scenario records archived_at non-null only for scenario 3 while scenarios 1 and 2 remain active",
      ],
      browserChecks: [
        "Recent runs column shows two dots on scenario 1, one flaky dot on scenario 2, and no dots on scenario 3",
        "inline Must pass shield switches to aria-pressed=true and must-pass protection bar shows Must-pass 2 and 2 must-pass failing now",
        "row menu marks scenario 2 must-pass and archives scenario 3",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Seeding (60s) + five UI_READY browser steps (load, inline must-pass, row menu must-pass, row menu archive, verify) + API/PG headroom.
    test.setTimeout(420_000);
    await prepareEvidenceViewport(page);

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      editableScenarios: true,
      refunds: 2,
      lookups: 1,
      useCases: { "@0": "Process refund request", "@1": "Process refund request", "@2": "Check order status" },
      completedRuns: [
        { outcomes: { "@0": ["passed", "passed"], "@1": ["passed", "failed"] }, minutesAgo: 40 },
        { outcomes: { "@0": ["failed", "failed"] }, minutesAgo: 10 },
      ],
    });
    const [firstKey, secondKey, thirdKey] = seed.scenarioKeys;
    await testInfo.attach("seeded", { contentType: "application/json", body: JSON.stringify(seed) });

    await test.step("ui: open Scenarios tab and verify recent runs dots", async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=scenarios`);
      const firstRow = page.getByRole("row", { name: openRow(firstKey) });
      const secondRow = page.getByRole("row", { name: openRow(secondKey) });
      const thirdRow = page.getByRole("row", { name: openRow(thirdKey) });
      await expect(firstRow).toBeVisible({ timeout: UI_READY });
      await expect(secondRow).toBeVisible({ timeout: UI_READY });
      await expect(thirdRow).toBeVisible({ timeout: UI_READY });
      await collapseBuilderRailForEvidence(page);

      await expect(firstRow.getByTestId("recent-runs-dots").getByRole("img")).toHaveCount(2, { timeout: UI_READY });
      await expect(secondRow.getByTestId("recent-runs-dots").getByRole("img")).toHaveCount(1, { timeout: UI_READY });
      await expect(thirdRow.getByTestId("recent-runs-dots")).toHaveCount(0, { timeout: UI_READY });
      await firstRow.getByTestId("recent-runs-dots").evaluate((el) => {
        let scroller: HTMLElement | null = el.parentElement;
        while (scroller && scroller.scrollWidth <= scroller.clientWidth + 2) {
          scroller = scroller.parentElement;
        }
        if (scroller) scroller.scrollLeft = scroller.scrollWidth;
      });
      await captureEvidenceShot(page, "02-list-right-columns.png");
    }, { timeout: UI_READY });

    await test.step("ui: toggle Must pass inline on first scenario", async () => {
      const firstRow = page.getByRole("row", { name: openRow(firstKey) });
      const amendDone = page.waitForResponse(
        (response) => response.url().includes("/scenarios/amend/") && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      const toggleBtn = firstRow.getByRole("button", { name: markMustPassLabel(firstKey), exact: true });
      await scrollClearOfStickyEdges(toggleBtn);
      await toggleBtn.click({ timeout: UI_READY });
      expect((await amendDone).status()).toBe(200);
      await expect(firstRow.getByRole("button", { name: removeMustPassLabel(firstKey), exact: true }))
        .toHaveAttribute("aria-pressed", "true", { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step("ui: mark second scenario must-pass and archive third via row menu", async () => {
      const secondRow = page.getByRole("row", { name: openRow(secondKey) });
      await secondRow.getByRole("button", { name: moreActionsLabel(secondKey), exact: true }).click({ timeout: UI_READY });
      await page.mouse.move(0, 0);
      await expect(page.getByRole("tooltip")).toHaveCount(0, { timeout: UI_READY });
      await captureEvidenceShot(page, "03-row-action-menu.png");
      const amendDone = page.waitForResponse(
        (response) => response.url().includes("/scenarios/amend/") && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await page.getByRole("menuitem", { name: "Mark must pass", exact: true }).click({ timeout: UI_READY });
      expect((await amendDone).status()).toBe(200);
      await expect(secondRow.getByRole("button", { name: removeMustPassLabel(secondKey), exact: true }))
        .toHaveAttribute("aria-pressed", "true", { timeout: UI_READY });
      const protectionBar = page.getByTestId("must-pass-protection-bar");
      await expect(protectionBar).toContainText("Must-pass 2", { timeout: UI_READY });
      await expect(protectionBar).toContainText("2 must-pass failing now", { timeout: UI_READY });

      const thirdRow = page.getByRole("row", { name: openRow(thirdKey) });
      await thirdRow.getByRole("button", { name: moreActionsLabel(thirdKey), exact: true }).click({ timeout: UI_READY });
      await page.getByRole("menuitem", { name: "Archive…", exact: true }).click({ timeout: UI_READY });
      const archiveDone = page.waitForResponse(
        (response) => response.url().includes(`/scenarios/${thirdKey}/archive/`) && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await page.getByRole("dialog").getByRole("button", { name: "Archive", exact: true }).click({ timeout: UI_READY });
      expect((await archiveDone).status()).toBe(200);
    }, { timeout: UI_READY });

    await test.step("api: recent_runs outcomes, must_pass flags, and must_pass_summary match", async () => {
      const activeList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        limit: 25,
      });
      expect(activeList.results.map((row) => row.scenario_key).sort()).toEqual([firstKey, secondKey].sort());
      const activeByKey = new Map(activeList.results.map((row) => [row.scenario_key, row]));
      const firstApiRow = activeByKey.get(firstKey);
      const secondApiRow = activeByKey.get(secondKey);
      expect(firstApiRow).toBeDefined();
      expect(secondApiRow).toBeDefined();

      const archivedList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        lifecycle: "archived",
        limit: 25,
      });
      expect(archivedList.results.map((row) => row.scenario_key)).toEqual([thirdKey]);
      const thirdApiRow = archivedList.results[0];

      // Check 1: recent_runs newest-first outcomes
      expect(firstApiRow!.recent_runs.map((run) => run.outcome)).toEqual(["failed", "passed"]);
      expect(secondApiRow!.recent_runs.map((run) => run.outcome)).toEqual(["flaky"]);
      expect(thirdApiRow.recent_runs).toEqual([]);

      // Check 2 (API): must_pass flags and protection summary counts
      expect(firstApiRow!.lifecycle.must_pass).toBe(true);
      expect(secondApiRow!.lifecycle.must_pass).toBe(true);
      expect(thirdApiRow.lifecycle.must_pass).toBe(false);
      expect(activeList.must_pass_summary.total).toBe(2);
      expect(activeList.must_pass_summary.failing_now).toBe(2);
    });

    await test.step("storage: draft must_pass flags and archived state persisted in Postgres", async () => {
      // Check 2 (Storage): draft suite version persists must_pass=true on scenarios 1 and 2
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
      expect(draftMustPassKeys).toEqual([firstKey, secondKey].sort());

      // Check 3 (Storage): only third scenario is archived in Postgres
      const rows = await probe.pg<ArchivedDbRow>(
        `SELECT scenario_key, (archived_at IS NOT NULL) AS archived
           FROM ${SCENARIOS_TABLE}
          WHERE job_id = $1
          ORDER BY scenario_key`,
        [seed.environmentId],
      );
      const expected = [
        { scenario_key: firstKey, archived: false },
        { scenario_key: secondKey, archived: false },
        { scenario_key: thirdKey, archived: true },
      ].sort((a, b) => a.scenario_key.localeCompare(b.scenario_key));
      expect(rows).toEqual(expected);
    });
  },
);
