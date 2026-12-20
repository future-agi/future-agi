import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { seedHarnessEnvironment } from "../../lib/simulate-seed";
import { captureEvidenceShot, collapseBuilderRailForEvidence, prepareEvidenceViewport } from "./scenarios-evidence";

// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. Mark all four scenarios proved in the seed: Needs review shows no "2 to rewrite" entry.
// 2. Write a different note than mintedNote when flagging @1: simulate_harness_quality_review.note fails exact equality.
// 3. Omit ?quality_review=flagged from the API query: scenario list returns 4 rows instead of exactly [@1].

const UI_READY = 60_000;
const PROVED = { format: 2, holds: true, proved: true, assumed: [], blocked_reason: null };
// Endpoints pinned from futureagi/simulate/urls.py, views/harness_quality_review.py, views/harness_environment.py.
const qualityReviewBulkPath = (envId: string) =>
  `/simulate/api/harness-environments/${envId}/scenarios/quality-review/bulk/`;
const qualityReviewPath = (envId: string, key: string) =>
  `/simulate/api/harness-environments/${envId}/scenarios/${key}/quality-review/`;
const jobsScenariosPath = (envId: string) => `/simulate/api/harness-jobs/${envId}/scenarios/`;
// Copy pinned from NeedsReviewMenu.tsx and QualityReviewDrawer.tsx.
const NOTE_PLACEHOLDER = "What's off — an unrealistic caller, a check that's wrong, a missing step…";
// Table pinned from futureagi/simulate/models/harness_quality_review.py.
const QUALITY_REVIEW_TABLE = "simulate_harness_quality_review";

interface QualityReviewApi {
  status: "unreviewed" | "looks_good" | "flagged" | "set_aside";
  note: string;
  reviewed_by: { id: string; name: string } | null;
  reviewed_at: string | null;
  stale: boolean;
}

interface QualityReviewCountsApi {
  total: number;
  unreviewed: number;
  looks_good: number;
  flagged: number;
  set_aside: number;
  stale: number;
}

interface ScenarioListApi {
  results: { scenario_key: string; quality_review: QualityReviewApi | null }[];
  quality_review_counts: QualityReviewCountsApi;
}

type QualityDbRow = { scenario_key: string; status: string; note: string; has_digest: boolean; has_reviewer: boolean };

test(
  "SIM-E2E-060: a person opens Needs review, spot-checks scenarios in Quality review with a note, and filters by quality review status",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-060",
      area: "simulate",
      userGoal:
        "A QA reviewer opens the consolidated Needs review menu, conducts human spot-checks (Looks good, Flag with note, Set aside) in the Quality review drawer, and filters scenarios by review outcome",
      steps: [
        "seed a built, versioned environment with four scenarios where two are proved and two are not proved",
        "open Scenarios tab and click Needs review to confirm both rewrite-needed and Quality review entries appear",
        "open Quality review drawer from the Needs review menu",
        "mark scenario 1 Looks good, flag scenario 2 with a minted review note, and mark scenario 3 Set aside",
        "verify simulate_harness_quality_review rows in Postgres, quality_review_counts rollup, ?quality_review=flagged/unreviewed filters, omitted-note preservation on PUT, and bulk review on scenario 4",
      ],
      backendChecks: [
        "simulate_harness_quality_review stores looks_good on scenario 1, flagged with the exact minted note on scenario 2, and set_aside on scenario 3 with non-empty reviewed_digest and reviewer, and preserves the note when a subsequent PUT omits note",
        "GET harness-jobs/<env>/scenarios/ returns exact quality_review_counts rollup and ?quality_review=flagged returns exactly scenario 2",
        "GET harness-jobs/<env>/scenarios/?quality_review=unreviewed returns exactly scenario 4, and POST scenarios/quality-review/bulk/ transitions scenario 4 to looks_good",
      ],
      browserChecks: [
        "Needs review popover displays 2 to rewrite and Quality review entries",
        "Quality review drawer shows Quality gate summary and To fix section once scenario 3 is set aside",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(360_000);
    await prepareEvidenceViewport(page);

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 2,
      lookups: 2,
      useCases: { "@0": "Process refund request", "@1": "Process refund request", "@2": "Check order status", "@3": "Check order status" },
      proofs: { "@0": PROVED, "@1": PROVED },
    });
    const [firstKey, secondKey, thirdKey, fourthKey] = seed.scenarioKeys;
    const mintedNote = `e2e-qnote-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    await testInfo.attach("seeded", { contentType: "application/json", body: JSON.stringify(seed) });
    await testInfo.attach("minted", { contentType: "application/json", body: JSON.stringify({ mintedNote }) });

    await test.step("ui: open Needs review menu and verify rewrite + Quality review notices", async () => {
      await page.goto(`/dashboard/simulate/environments/${seed.environmentId}?tab=scenarios`);
      await expect(page.getByRole("button", { name: /Needs review/i })).toBeVisible({ timeout: UI_READY });
      await collapseBuilderRailForEvidence(page);
      await page.getByRole("button", { name: /Needs review/i }).click({ timeout: UI_READY });
      await expect(page.getByText("2 to rewrite", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText("Quality review", { exact: true })).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "12-needs-review-menu.png");
    }, { timeout: UI_READY });

    await test.step("ui: open Quality review drawer and spot-check three scenarios", async () => {
      await page.getByTestId("needs-review-row-quality-review").getByRole("button", { name: "Review", exact: true }).click({ timeout: UI_READY });
      await expect(page.getByTestId(`quality-row-${firstKey}`)).toBeVisible({ timeout: UI_READY });

      // Mark first scenario Looks good
      const firstPut = page.waitForResponse(
        (response) => response.url().includes(qualityReviewPath(seed.environmentId, firstKey)) && response.request().method() === "PUT",
        { timeout: UI_READY },
      );
      await page.getByTestId(`quality-row-${firstKey}`).getByRole("button", { name: "Looks good", exact: true }).click({ timeout: UI_READY });
      expect((await firstPut).status()).toBe(200);

      // Flag second scenario with minted note
      const secondFlagPut = page.waitForResponse(
        (response) => response.url().includes(qualityReviewPath(seed.environmentId, secondKey)) && response.request().method() === "PUT",
        { timeout: UI_READY },
      );
      const secondRow = page.getByTestId(`quality-row-${secondKey}`);
      await secondRow.getByRole("button", { name: "Flag", exact: true }).click({ timeout: UI_READY });
      expect((await secondFlagPut).status()).toBe(200);

      const noteInput = secondRow.getByPlaceholder(NOTE_PLACEHOLDER);
      await noteInput.fill(mintedNote, { timeout: UI_READY });
      const secondNotePut = page.waitForResponse(
        (response) => response.url().includes(qualityReviewPath(seed.environmentId, secondKey)) && response.request().method() === "PUT",
        { timeout: UI_READY },
      );
      await secondRow.getByRole("button", { name: "Save note", exact: true }).click({ timeout: UI_READY });
      expect((await secondNotePut).status()).toBe(200);

      // Mark third scenario Set aside
      const thirdPut = page.waitForResponse(
        (response) => response.url().includes(qualityReviewPath(seed.environmentId, thirdKey)) && response.request().method() === "PUT",
        { timeout: UI_READY },
      );
      await page.getByTestId(`quality-row-${thirdKey}`).getByRole("button", { name: "Set aside", exact: true }).click({ timeout: UI_READY });
      expect((await thirdPut).status()).toBe(200);

      await expect(page.getByTestId("quality-to-fix")).toBeVisible({ timeout: UI_READY });
      await captureEvidenceShot(page, "13-quality-review-drawer.png");
    }, { timeout: UI_READY });

    await test.step("storage + api: Postgres reviews, quality_review_counts, note preservation, and bulk endpoint match", async () => {
      // Check 1 (Storage + omitted-note preservation on PUT)
      const rows = await probe.pg<QualityDbRow>(
        `SELECT scenario_key, status, note, (reviewed_digest <> '') AS has_digest, (reviewed_by_id IS NOT NULL) AS has_reviewer
           FROM ${QUALITY_REVIEW_TABLE}
          WHERE environment_id = $1 AND deleted = false
          ORDER BY scenario_key`,
        [seed.environmentId],
      );
      const expectedRows = [
        { scenario_key: firstKey, status: "looks_good", note: "", has_digest: true, has_reviewer: true },
        { scenario_key: secondKey, status: "flagged", note: mintedNote, has_digest: true, has_reviewer: true },
        { scenario_key: thirdKey, status: "set_aside", note: "", has_digest: true, has_reviewer: true },
      ].sort((a, b) => a.scenario_key.localeCompare(b.scenario_key));
      expect(rows).toEqual(expectedRows);

      const preservedPut = await actor.api.put<{ scenario_key: string; quality_review: QualityReviewApi }>(
        qualityReviewPath(seed.environmentId, secondKey),
        { status: "flagged" },
      );
      expect(preservedPut.quality_review.note).toBe(mintedNote);

      // Check 2 (API quality_review_counts + ?quality_review=flagged)
      const fullList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), { limit: 25 });
      expect(fullList.quality_review_counts).toEqual({
        total: 4,
        unreviewed: 1,
        looks_good: 1,
        flagged: 1,
        set_aside: 1,
        stale: 0,
      });

      const flaggedList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        limit: 25,
        quality_review: "flagged",
      });
      expect(flaggedList.results.map((row) => row.scenario_key)).toEqual([secondKey]);
      expect(flaggedList.results[0].quality_review).not.toBeNull();
      expect(flaggedList.results[0].quality_review!.note).toBe(mintedNote);

      // Check 3 (API ?quality_review=unreviewed + bulk quality review)
      const unreviewedList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), {
        limit: 25,
        quality_review: "unreviewed",
      });
      expect(unreviewedList.results.map((row) => row.scenario_key)).toEqual([fourthKey]);

      const bulkRes = await actor.api.post<{ reviews: { scenario_key: string; quality_review: QualityReviewApi }[] }>(
        qualityReviewBulkPath(seed.environmentId),
        { scenario_keys: [fourthKey], status: "looks_good" },
      );
      expect(bulkRes.reviews.map((item) => ({ key: item.scenario_key, status: item.quality_review.status })))
        .toEqual([{ key: fourthKey, status: "looks_good" }]);

      const afterBulkList = await actor.api.get<ScenarioListApi>(jobsScenariosPath(seed.environmentId), { limit: 25 });
      expect(afterBulkList.quality_review_counts).toEqual({
        total: 4,
        unreviewed: 0,
        looks_good: 2,
        flagged: 1,
        set_aside: 1,
        stale: 0,
      });
    });
  },
);
