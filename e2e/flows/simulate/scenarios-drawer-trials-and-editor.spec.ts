import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { seedHarnessEnvironment } from "../../lib/simulate-seed";
import { captureEvidenceShot, collapseBuilderRailForEvidence, prepareEvidenceViewport } from "./scenarios-evidence";

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. Seed run 2 with 2 trials instead of 3 (or drop comparable: false): GET scenarios/<key>/runs/ trial outcomes mismatch.
// 2. Skip adding the wrong-way example before saving: simulate_harness_suite_version draft lacks the minted negative_controls slug.
// 3. Leave Must pass unchecked in ScenarioEditor: scenarios list API reports must_pass=false on the edited scenario.

const UI_READY = 60_000;
// Endpoints pinned from futureagi/simulate/urls.py and views/harness_environment.py.
const scenarioRunsPath = (envId: string, key: string) =>
  `/simulate/api/harness-environments/${envId}/scenarios/${key}/runs/`;
const jobsScenariosPath = (envId: string) => `/simulate/api/harness-jobs/${envId}/scenarios/`;
// Copy pinned from ScenarioDrawer.jsx, ScenarioDrawerSummary.tsx, TrialsByRunPanel.tsx, ScenarioEditor.jsx, NegativeControlsEditor.tsx, BuilderEditCommands.tsx, scenarioEditor.constants.js.
const openRow = (name: string) => `Open ${name}`;
const SAVE_SCENARIO = "Save scenario";
const markMustPassLabel = (name: string) => `Mark ${name} as must pass`;
const removeMustPassLabel = (name: string) => `Remove must pass from ${name}`;
// Table pinned from futureagi/simulate/models/harness_versioning.py (HarnessSuiteVersion.Meta.db_table).
const SUITE_VERSION_TABLE = "simulate_harness_suite_version";

interface ScenarioRunsApi {
  scenario_key: string;
  runs: {
    test_execution_id: string;
    outcome: "passed" | "failed" | "flaky" | "inconclusive";
    passed_trials: number;
    failed_trials: number;
    inconclusive_trials: number;
    total_trials: number;
    trials: { trial_index: number; call_execution_id: string; outcome: string; comparable: boolean }[];
  }[];
  truncated: boolean;
}

interface ScenarioListApi {
  results: { scenario_key: string; lifecycle: { must_pass: boolean } }[];
}

type DraftScenarioDoc = {
  scenario_key?: string;
  name?: string;
  negative_controls?: { name: string; why: string }[];
  must_pass?: boolean;
};
type DraftControlsRow = { documents: { scenarios: DraftScenarioDoc[] } };

test(
  "SIM-E2E-061: a person inspects ScenarioDrawer summary tiles and Trials by run, then edits Must-pass, Must-not controls, and builder commands in ScenarioEditor",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-061",
      area: "simulate",
      userGoal:
        "An engineer inspects a scenario's 4 summary tiles and per-run trial outcomes in ScenarioDrawer, then opens ScenarioEditor to configure Must-pass and Must-not wrong-way examples and use Edit through the builder commands",
      steps: [
        "seed a built, versioned environment with two scenarios and two completed 3-trial runs on scenario 1 (flaky with 1 non-comparable trial and passed 3/3)",
        "open Scenarios tab and click scenario 1 to open ScenarioDrawer",
        "verify the 4 summary tiles (Recent runs 1/2, Sub-goals 1, Checks Proved, Changes None), inline Must pass toggle, and Trials by run dots including the hollow non-comparable dot",
        "click Edit to open ScenarioEditor and verify Edit through the builder renders all three copy-as-command blocks",
        "add a minted Must not wrong-way example, enable Must pass, and save the scenario",
        "verify GET scenarios/ and Postgres suite draft reflect the minted wrong-way example and must_pass=true",
      ],
      backendChecks: [
        "GET harness-environments/<env>/scenarios/<key>/runs/ returns two runs newest-first with exact trial outcomes and comparable flags",
        "simulate_harness_suite_version draft persists the minted Must not negative_controls slug and why text on scenario 1",
        "GET harness-jobs/<env>/scenarios/ reports lifecycle.must_pass=true on scenario 1",
      ],
      browserChecks: [
        "ScenarioDrawer renders scenario-summary-tiles (Recent runs 1/2, Sub-goals 1, Checks Proved, Changes None) and trials-by-run-panel with 6 trial dots across 2 runs including 1 not-comparable dot",
        "ScenarioEditor displays builder-edit-commands with Copy and Open in builder actions for What the caller wants, Setup, and What we measure",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(360_000);
    await prepareEvidenceViewport(page);

    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`.replace(/[^a-z0-9]/gi, "").toLowerCase();
    const controlSlug = `e2e_skip_${suffix}`;
    const controlWhy = `Issues refund without verify ${suffix}`;
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      editableScenarios: true,
      refunds: 1,
      lookups: 1,
      useCases: { "@0": "Process refund request", "@1": "Check order status" },
      completedRuns: [
        { outcomes: { "@0": ["passed", "passed", "passed"] }, minutesAgo: 45 },
        {
          outcomes: {
            "@0": ["passed", "failed", { outcome: "passed", comparable: false }],
          },
          minutesAgo: 10,
        },
      ],
    });
    const [firstKey] = seed.scenarioKeys;
    await testInfo.attach("seeded", { contentType: "application/json", body: JSON.stringify(seed) });
    await testInfo.attach("minted", { contentType: "application/json", body: JSON.stringify({ controlSlug, controlWhy }) });

    await test.step("ui: open ScenarioDrawer and verify 4 summary tiles and Trials by run", async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=scenarios`);
      await expect(page.getByRole("row", { name: openRow(firstKey) })).toBeVisible({ timeout: UI_READY });
      await collapseBuilderRailForEvidence(page);
      const runsLoaded = page.waitForResponse(
        (response) => response.url().includes(scenarioRunsPath(seed.environmentId, firstKey)) && response.request().method() === "GET",
        { timeout: UI_READY },
      );
      await page.getByRole("row", { name: openRow(firstKey) }).click({ timeout: UI_READY });
      expect((await runsLoaded).status()).toBe(200);

      const summaryTiles = page.getByTestId("scenario-summary-tiles");
      await expect(summaryTiles).toBeVisible({ timeout: UI_READY });
      await expect(summaryTiles).toContainText("Recent runs", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("1/2", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("Sub-goals", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("1", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("Checks", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("Proved", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("Changes", { timeout: UI_READY });
      await expect(summaryTiles).toContainText("None", { timeout: UI_READY });

      const trialsPanel = page.getByTestId("trials-by-run-panel");
      await expect(trialsPanel).toBeVisible({ timeout: UI_READY });
      await expect(trialsPanel.getByRole("img")).toHaveCount(6, { timeout: UI_READY });
      await expect(trialsPanel.getByRole("img", { name: /not comparable/i })).toHaveCount(1, { timeout: UI_READY });
      await captureEvidenceShot(page, "14-scenario-drawer-top.png");
      const tagsSection = page.getByTestId("scenario-tags-and-suites");
      await expect(tagsSection).toBeVisible({ timeout: UI_READY });
      await tagsSection.scrollIntoViewIfNeeded({ timeout: UI_READY });
      await page.evaluate(() => {
        const papers = document.querySelectorAll(".MuiDrawer-paper");
        const topPaper = papers[papers.length - 1];
        if (!topPaper) return;
        for (const el of [topPaper, ...topPaper.querySelectorAll("*")]) {
          if (el.scrollHeight > el.clientHeight + 20) {
            el.scrollTop = el.scrollHeight;
          }
        }
      });
      await page.waitForTimeout(150);
      await captureEvidenceShot(page, "15-scenario-drawer-mid.png");
    }, { timeout: UI_READY });

    await test.step("ui: open ScenarioEditor, verify builder commands, add Must not control + Must pass, and save", async () => {
      await page.getByRole("button", { name: "Edit scenario", exact: true }).click({ timeout: UI_READY });
      const builderCommands = page.getByTestId("builder-edit-commands");
      await expect(builderCommands).toBeVisible({ timeout: UI_READY });
      await expect(builderCommands.getByRole("button", { name: "Copy command for What the caller wants", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(builderCommands.getByRole("button", { name: "Open in builder for Setup / world state", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(builderCommands.getByRole("button", { name: "Open in builder for What we measure (checks)", exact: true })).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "16-scenario-editor-top.png");

      // Enable Must pass inside editor
      const editorMustPass = page.getByRole("button", { name: markMustPassLabel(firstKey), exact: true });
      await editorMustPass.click({ timeout: UI_READY });
      await expect(page.getByRole("button", { name: removeMustPassLabel(firstKey), exact: true }))
        .toHaveAttribute("aria-pressed", "true", { timeout: UI_READY });

      // Add a minted Must not wrong-way example
      const negEditor = page.getByTestId("negative-controls-editor");
      await expect(negEditor).toBeVisible({ timeout: UI_READY });
      await negEditor.getByRole("button", { name: "Add wrong-way example", exact: true }).click({ timeout: UI_READY });
      await negEditor.getByLabel("Control slug", { exact: true }).fill(controlSlug, { timeout: UI_READY });
      await negEditor.getByLabel("Wrong behaviour", { exact: true }).fill(controlWhy, { timeout: UI_READY });
      await negEditor.getByLabel("Tool name", { exact: true }).fill("issue_refund", { timeout: UI_READY });
      await negEditor.getByRole("button", { name: "looked_up", exact: true }).click({ timeout: UI_READY });
      await builderCommands.scrollIntoViewIfNeeded({ timeout: UI_READY });
      await page.waitForTimeout(150);
      await captureEvidenceShot(page, "17-scenario-editor-builder-commands.png");

      const amendDone = page.waitForResponse(
        (response) => response.url().includes("/scenarios/amend/") && response.request().method() === "POST",
        { timeout: UI_READY },
      );
      await page.getByRole("button", { name: SAVE_SCENARIO, exact: true }).click({ timeout: UI_READY });
      expect((await amendDone).status()).toBe(200);
    }, { timeout: UI_READY });

    await test.step("api + storage: Trials by run, negative_controls, and must_pass persisted cleanly", async () => {
      // Check 1 (Trials by run API)
      const runsApi = await actor.api.get<ScenarioRunsApi>(scenarioRunsPath(seed.environmentId, firstKey));
      expect(runsApi.scenario_key).toBe(firstKey);
      expect(runsApi.runs.map((run) => ({
        outcome: run.outcome,
        passed: run.passed_trials,
        failed: run.failed_trials,
        inconclusive: run.inconclusive_trials,
        trials: run.trials.map((trial) => ({ outcome: trial.outcome, comparable: trial.comparable })),
      }))).toEqual([
        {
          outcome: "flaky",
          passed: 1,
          failed: 1,
          inconclusive: 1,
          trials: [
            { outcome: "passed", comparable: true },
            { outcome: "failed", comparable: true },
            { outcome: "passed", comparable: false },
          ],
        },
        {
          outcome: "passed",
          passed: 3,
          failed: 0,
          inconclusive: 0,
          trials: [
            { outcome: "passed", comparable: true },
            { outcome: "passed", comparable: true },
            { outcome: "passed", comparable: true },
          ],
        },
      ]);

      // Check 2 (Postgres suite draft negative_controls)
      const drafts = await probe.pg<DraftControlsRow>(
        `SELECT documents FROM ${SUITE_VERSION_TABLE}
          WHERE job_id = $1 AND status = 'draft' AND deleted = false
          ORDER BY updated_at DESC LIMIT 1`,
        [seed.environmentId],
      );
      expect(drafts).toHaveLength(1);
      expect(Array.isArray(drafts[0].documents.scenarios)).toBe(true);
      const savedScenario = drafts[0].documents.scenarios.find(
        (doc) => doc.scenario_key === firstKey || doc.name === firstKey,
      );
      expect(savedScenario).toBeDefined();
      expect(savedScenario!.negative_controls).toEqual(
        expect.arrayContaining([expect.objectContaining({ name: controlSlug, why: controlWhy })]),
      );

      // Check 3 (Scenarios list API must_pass)
      const list = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), { limit: 25 });
      const row = list.results.find((item) => item.scenario_key === firstKey);
      expect(row).toBeDefined();
      expect(row!.lifecycle.must_pass).toBe(true);
    });
  },
);
