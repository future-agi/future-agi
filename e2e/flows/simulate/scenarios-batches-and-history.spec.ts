import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { seedHarnessEnvironment } from "../../lib/simulate-seed";
import { captureEvidenceShot, collapseBuilderRailForEvidence, prepareEvidenceViewport } from "./scenarios-evidence";

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. Seed only one batch instead of two: simulate_harness_scenario_batch has 1 row instead of 2 and scenario batch assignment fails.
// 2. Omit completedRuns from the seed: GET scenarios/history/ has no kind="run" entry.
// 3. Omit before_id when paginating history or omit group_by=batch: compound cursor or batch ordering fails.

const UI_READY = 60_000;
// Endpoints pinned from futureagi/simulate/urls.py, views/harness_environment.py, selectors/harness_history.py.
const historyPath = (envId: string) => `/simulate/api/harness-environments/${envId}/scenarios/history/`;
const jobsScenariosPath = (envId: string) => `/simulate/api/harness-jobs/${envId}/scenarios/`;
// Copy pinned from ScenarioBatchContainer.tsx and ScenarioHistoryDrawer.tsx.
const openRow = (name: string) => `Open ${name}`;
const ENV_VERSION_NOTE = "Runs before and after this aren't the same test";
// Tables pinned from futureagi/simulate/models/harness_scenario_batches.py and hosted_harness.py.
const BATCH_TABLE = "simulate_harness_scenario_batch";
const SCENARIOS_TABLE = "simulate_hosted_harness_scenario";

interface HistoryEntryApi {
  id: string;
  kind: "run" | "suite_version" | "environment_version" | "evidence_import";
  occurred_at: string;
  title: string;
  summary: string;
  version_label: string | null;
  run_id: string | null;
  test_execution_id: string | null;
}

interface HistoryResponseApi {
  results: HistoryEntryApi[];
  next_before: string | null;
  next_before_id: string | null;
  has_more: boolean;
}

interface ScenarioRowApi {
  scenario_key: string;
  provenance_source: string | null;
  batch: { id: string; label: string; source: string } | null;
}

interface ScenarioListApi {
  results: ScenarioRowApi[];
  groups: { name: string; count: number; total?: number }[];
}

type BatchDbRow = { id: string; source: string; label: string };
type ScenarioBatchAssignRow = { scenario_key: string; batch_id: string | null };

test(
  "SIM-E2E-059: a person collapses and expands per-scenario batches and inspects the chronological Scenario history timeline drawer",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-059",
      area: "simulate",
      userGoal:
        "A developer views scenarios grouped in collapsible provenance batches (who added them, how, and when) and opens the Scenario history drawer to inspect runs, batches, and environment versions on one timeline",
      steps: [
        "seed a built, versioned environment with four scenarios split across two provenance batches (derived build + manual addition) and one completed run",
        "open Scenarios tab and verify both collapsible batch containers render with Hide N toggles",
        "click Hide 2 on the newest batch container, confirm its inner rows hide while the older batch rows stay visible, then click Show 2 scenarios to restore",
        "open the Scenario history drawer from the toolbar clock button and verify chronological runs, suite versions, and environment versions",
        "verify GET scenarios/history/ (unfiltered, compound (before, before_id) cursor pagination, and kind=run), GET scenarios/ batch/provenance_source and group_by=batch ordering, and Postgres batch links",
      ],
      backendChecks: [
        "simulate_harness_scenario_batch stores both provenance batches and simulate_hosted_harness_scenario links each scenario to its exact batch_id",
        "GET harness-jobs/<env>/scenarios/ returns exact batch metadata, normalized ScenarioSource provenance_source, and newest-first group_by=batch groups",
        "GET harness-environments/<env>/scenarios/history/ returns exact kinds [environment_version, run, suite_version], paginates cleanly with compound (before, before_id), and kind=run returns only the seeded run",
      ],
      browserChecks: [
        "both batch containers render and Hide 2 / Show 2 scenarios collapses and restores only the targeted batch rows",
        "Scenario history drawer displays Scenario history heading, run and environment version timeline dots, and the environment version comparison note",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(360_000);
    await prepareEvidenceViewport(page);

    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const derivedLabel = `e2e-build-${suffix}`;
    const manualLabel = `e2e-manual-${suffix}`;
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 2,
      useCases: { "@0": "Process refund request", "@1": "Process refund request", "@2": "Check order status", "@3": "Check order status" },
      mustPassKeys: ["@0", "@2"],
      batches: [
        { source: "derived", label: derivedLabel, keys: ["@0", "@1"], minutesAgo: 90 },
        { source: "manual", label: manualLabel, keys: ["@2", "@3"], minutesAgo: 20 },
      ],
      completedRuns: [
        { outcomes: { "@0": ["passed", "passed"], "@2": ["failed", "failed"] }, minutesAgo: 5 },
      ],
    });
    expect(seed.batches).toBeDefined();
    expect(seed.completedRuns).toBeDefined();
    const [refundA, refundB] = seed.refundKeys;
    const [lookupA, lookupB] = seed.lookupKeys;
    const [derivedBatch, manualBatch] = seed.batches!;
    const [seededRun] = seed.completedRuns!;
    await testInfo.attach("seeded", { contentType: "application/json", body: JSON.stringify(seed) });

    await test.step("ui: verify outer batch containers collapse and expand independently", async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=scenarios`);
      const manualContainer = page.getByTestId(`scenario-batch-container-${manualBatch.batchId}`);
      const derivedContainer = page.getByTestId(`scenario-batch-container-${derivedBatch.batchId}`);
      await expect(manualContainer).toBeVisible({ timeout: UI_READY });
      await expect(derivedContainer).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(lookupA) })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(refundA) })).toBeVisible({ timeout: UI_READY });
      await collapseBuilderRailForEvidence(page);
      await captureEvidenceShot(page, "01-list-and-batches.png");

      await manualContainer.getByRole("button", { name: "Hide 2", exact: true }).click({ timeout: UI_READY });
      await expect(manualContainer.getByRole("button", { name: "Show 2 scenarios", exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(lookupA) })).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(lookupB) })).toHaveCount(0, { timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(refundA) })).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "04-batches-hidden.png");

      await manualContainer.getByRole("button", { name: "Show 2 scenarios", exact: true }).click({ timeout: UI_READY });
      await expect(page.getByRole("row", { name: openRow(lookupA) })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step("ui: open Scenario history drawer and inspect timeline entries", async () => {
      const historyLoaded = page.waitForResponse(
        (response) => response.url().includes(historyPath(seed.environmentId)) && response.request().method() === "GET",
        { timeout: UI_READY },
      );
      await page.getByRole("button", { name: "History", exact: true }).click({ timeout: UI_READY });
      expect((await historyLoaded).status()).toBe(200);

      await expect(page.getByText("Scenario history", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId(`history-dot-${seededRun.runId}`)).toHaveAttribute("data-shape", "square", { timeout: UI_READY });
      await expect(page.getByTestId(`history-dot-${seed.environmentVersionId}`)).toHaveAttribute("data-shape", "diamond", { timeout: UI_READY });
      await expect(page.getByText(ENV_VERSION_NOTE).first()).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "11-history-drawer.png");
    }, { timeout: UI_READY });

    await test.step("storage + api: batch provenance, group_by=batch, and compound history cursor match", async () => {
      // Check 1 (Storage)
      const batchesDb = await probe.pg<BatchDbRow>(
        `SELECT id::text, source, label FROM ${BATCH_TABLE} WHERE environment_id = $1 AND deleted = false ORDER BY source`,
        [seed.environmentId],
      );
      expect(batchesDb).toEqual([
        { id: derivedBatch.batchId, source: "derived", label: derivedLabel },
        { id: manualBatch.batchId, source: "manual", label: manualLabel },
      ]);
      const assignDb = await probe.pg<ScenarioBatchAssignRow>(
        `SELECT scenario_key, batch_id::text FROM ${SCENARIOS_TABLE} WHERE job_id = $1 ORDER BY scenario_key`,
        [seed.environmentId],
      );
      const expectedAssign = [
        { scenario_key: refundA, batch_id: derivedBatch.batchId },
        { scenario_key: refundB, batch_id: derivedBatch.batchId },
        { scenario_key: lookupA, batch_id: manualBatch.batchId },
        { scenario_key: lookupB, batch_id: manualBatch.batchId },
      ].sort((a, b) => a.scenario_key.localeCompare(b.scenario_key));
      expect(assignDb).toEqual(expectedAssign);

      // Check 2 (Scenarios API batch, provenance_source, and group_by=batch)
      const groupedList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        limit: 25,
        group_by: "batch",
      });
      for (const row of groupedList.results) {
        expect(row.batch).not.toBeNull();
      }
      const apiBatchByKey = Object.fromEntries(
        groupedList.results.map((row) => [row.scenario_key, { batchId: row.batch!.id, source: row.provenance_source }]),
      );
      expect(apiBatchByKey).toEqual({
        [refundA]: { batchId: derivedBatch.batchId, source: "derived" },
        [refundB]: { batchId: derivedBatch.batchId, source: "derived" },
        [lookupA]: { batchId: manualBatch.batchId, source: "manual" },
        [lookupB]: { batchId: manualBatch.batchId, source: "manual" },
      });
      expect(groupedList.groups.map((group) => ({ name: group.name, count: group.count }))).toEqual([
        { name: manualLabel, count: 2 },
        { name: derivedLabel, count: 2 },
      ]);

      // Check 3 (History API unfiltered, compound (before, before_id) cursor, and kind=run)
      const historyAll = await actor.api.get<HistoryResponseApi>(historyPath(seed.environmentId));
      const kinds = [...new Set(historyAll.results.map((entry) => entry.kind))].sort();
      expect(kinds).toEqual(["environment_version", "run", "suite_version"]);

      const page1 = await actor.api.get<HistoryResponseApi>(historyPath(seed.environmentId), { limit: 1 });
      expect(page1.results).toHaveLength(1);
      expect(page1.has_more).toBe(true);
      expect(page1.next_before).not.toBeNull();
      expect(page1.next_before_id).not.toBeNull();

      const page2 = await actor.api.get<HistoryResponseApi>(historyPath(seed.environmentId), {
        limit: 1,
        before: page1.next_before!,
        before_id: page1.next_before_id!,
      });
      expect(page2.results).toHaveLength(1);
      expect(page2.results[0].id).not.toBe(page1.results[0].id);

      const historyRuns = await actor.api.get<HistoryResponseApi>(historyPath(seed.environmentId), { kind: "run" });
      expect(historyRuns.results.map((entry) => entry.run_id)).toEqual([seededRun.runId]);
    });
  },
);
