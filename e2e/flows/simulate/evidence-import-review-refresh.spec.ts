import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { seedEnvironment } from '../../lib/environment-seed';
import { landEvidenceBatch } from '../../lib/simulate-seed';

// In a Simulate environment with two open evidence imports sharing conversations,
// rejecting or merging a drafted case on import A invalidates and refreshes import B's
// review without a page reload:
// - Rejecting A's case promotes B's repeat from "Already in this environment" (duplicate)
//   to waiting (pending) with duplicate_of cleared.
// - Merging two drafted cases on A relinks B's repeat of the merged case onto the kept case,
//   and reopening B's review fetches fresh review and case-detail state reflecting the move.

const UI_READY = 60_000;

// Navigation and UI copy pinned from:
// - frontend/src/layouts/dashboard/config-navigation.jsx ("Environments")
// - frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx
// - frontend/src/sections/simulate/environments/evidence/DraftImports.jsx
// - frontend/src/sections/simulate/environments/evidence/reviewCopy.ts
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const BADGE_DUPLICATE = 'Already in this environment';
const BADGE_REJECTED = 'Rejected';
const BADGE_MERGED = 'Merged';
const REJECT_PLACEHOLDER = "Why reject it (kept in the import's history)";

const importsPath = (env: string) =>
  `/simulate/api/harness-environments/${env}/evidence-imports/`;
const importRoute = (env: string, id: string, tail: string) =>
  `${importsPath(env)}${id}/${tail}`;

interface ReviewCase {
  id: string;
  source_id: string;
  status: string;
  merged_into: string | null;
}

interface ReviewPayload {
  id: string;
  drafting: boolean;
  progress: {
    total: number;
    pending: number;
    drafted: number;
    rejected: number;
    merged: number;
  };
  cases: ReviewCase[];
}

interface CaseDetailPayload {
  id: string;
  status: string;
  duplicate_of: {
    import_id: string;
    case_id: string;
    scenario_name: string;
  } | null;
}

interface CaseRow {
  id: string;
  status: string;
  duplicate_of_id: string | null;
  merged_into_id: string | null;
}

const matchingResponse =
  (method: string, pathSuffix: string) => (response: Response) =>
    response.request().method() === method &&
    new URL(response.url()).pathname.endsWith(pathSuffix);

test(
  'SIM-E2E-103: rejecting or merging a case on one evidence import review refreshes another import review without a reload',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-103',
      area: 'simulate',
      userGoal:
        "A person with two open evidence imports in a Simulate environment rejects and merges cases on one import review, and sees the other import's review reflect each moved case without reloading the page",
      steps: [
        "seed a built environment (lib/environment-seed.ts), create transcript import A with three cases, draft and land its batch (lib/simulate-seed.ts), then create transcript import B with one unique case plus repeats of A's first and third transcripts",
        'sign in through the sign-in page and open the seeded environment Scenarios tab through the sidebar and list search',
        'expand Draft imports, open import B review first so its initial review is cached, confirm both repeats show Already in this environment, then close the review',
        'open import A review, reject the first drafted case with a reason, and close the review',
        'reopen import B review without reloading and verify the promoted copy is no longer marked Already in this environment',
        'reopen import A review, merge the remaining two drafted cases, and close the review',
        'reopen import B review without reloading, open the repeat of the merged case, and verify it now points to the kept case',
      ],
      backendChecks: [
        'before browser actions: import B holds bOwn pending, bReject duplicate of aReject, and bMerge duplicate of aMerge in simulate_evidence_import_case',
        'after Reject on import A: POST …/reject/ answers 200; Postgres shows aReject rejected and bReject promoted to pending with duplicate_of_id cleared',
        'reopening import B after Reject sends a fresh GET …/{importB}/review/ answering 200 with bReject pending and bMerge still duplicate',
        'after Merge on import A: POST …/merge/ answers 200; Postgres shows aKeep drafted, aMerge merged into aKeep, and bMerge relinked with duplicate_of_id = aKeep',
        'reopening import B after Merge sends a fresh GET …/{importB}/review/ answering 200 and GET …/{importB}/cases/{bMerge}/ returns duplicate_of.case_id = aKeep',
      ],
      browserChecks: [
        'initial import B review shows Already in this environment on both repeat rows and not on bOwn',
        'import A review shows Rejected on aReject after reject and Merged on aMerge after merge',
        'import B review drops Already in this environment on bReject after Reject without a page reload, while bMerge keeps the badge',
      ],
    }),
  },
  async ({ actor, page, probe }, testInfo) => {
    // Environment seed (~30 s), builder stand-in batch landing (up to ~150 s), and UI steps.
    test.setTimeout(360_000);
    const suffix = redactionSafeSuffix(testInfo.workerIndex);
    const envName = `e2e-sim103-env-${suffix}`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name: envName,
    });
    const env = environment.environmentId;

    const rejectText = `User: parcel status for ref ${suffix} alpha?\nAgent: Checking parcel alpha now.`;
    const keepText = `User: cancel booking for ref ${suffix} beta?\nAgent: Cancelling booking beta now.`;
    const mergeText = `User: issue refund for ref ${suffix} gamma?\nAgent: Issuing refund gamma now.`;
    const ownText = `User: update address for ref ${suffix} delta?\nAgent: Updating address delta now.`;

    const createdA = await actor.api.post<{ id: string }>(importsPath(env), {
      source_kind: 'transcript',
      production: false,
      goal: 'reproduce',
      transcripts: [
        { name: `e2e-sim103-a1-${suffix}`, format: 'text', text: rejectText },
        { name: `e2e-sim103-a2-${suffix}`, format: 'text', text: keepText },
        { name: `e2e-sim103-a3-${suffix}`, format: 'text', text: mergeText },
      ],
    });
    const importA = createdA.id;

    await actor.api.post<ReviewPayload>(importRoute(env, importA, 'draft/'), {
      all_pending: true,
    });
    const landed = landEvidenceBatch({ importId: importA });
    const reviewA0 = await actor.api.get<ReviewPayload>(
      importRoute(env, importA, 'review/'),
    );
    const caseBySource = (cases: ReviewCase[], sourceId: string) => {
      const found = cases.find((one) => one.source_id === sourceId);
      if (!found) throw new Error(`Missing case for ${sourceId}`);
      return found;
    };
    const aReject = caseBySource(reviewA0.cases, 'transcript-1').id;
    const aKeep = caseBySource(reviewA0.cases, 'transcript-2').id;
    const aMerge = caseBySource(reviewA0.cases, 'transcript-3').id;
    expect(reviewA0.cases.map((one) => one.status)).toEqual([
      'drafted',
      'drafted',
      'drafted',
    ]);

    const createdB = await actor.api.post<{ id: string }>(importsPath(env), {
      source_kind: 'transcript',
      production: false,
      goal: 'reproduce',
      transcripts: [
        { name: `e2e-sim103-b-own-${suffix}`, format: 'text', text: ownText },
        { name: `e2e-sim103-b-rej-${suffix}`, format: 'text', text: rejectText },
        { name: `e2e-sim103-b-mrg-${suffix}`, format: 'text', text: mergeText },
      ],
    });
    const importB = createdB.id;
    const reviewB0 = await actor.api.get<ReviewPayload>(
      importRoute(env, importB, 'review/'),
    );
    const bOwn = caseBySource(reviewB0.cases, 'transcript-1').id;
    const bReject = caseBySource(reviewB0.cases, 'transcript-2').id;
    const bMerge = caseBySource(reviewB0.cases, 'transcript-3').id;

    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        env,
        envName,
        importA,
        importB,
        landed,
        casesA: { aReject, aKeep, aMerge },
        casesB: { bOwn, bReject, bMerge },
      }),
    });

    const readCases = async (ids: string[]) => {
      const rows = await probe.pg<CaseRow>(
        `SELECT id::text, status, duplicate_of_id::text, merged_into_id::text
           FROM simulate_evidence_import_case
          WHERE id = ANY($1::uuid[])`,
        [ids],
      );
      return Object.fromEntries(rows.map((row) => [row.id, row]));
    };

    const beforeDb = await readCases([bOwn, bReject, bMerge]);
    expect(beforeDb[bOwn]).toMatchObject({
      status: 'pending',
      duplicate_of_id: null,
    });
    expect(beforeDb[bReject]).toMatchObject({
      status: 'duplicate',
      duplicate_of_id: aReject,
    });
    expect(beforeDb[bMerge]).toMatchObject({
      status: 'duplicate',
      duplicate_of_id: aMerge,
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the environment Scenarios tab', async () => {
      await page
        .getByRole('link', { name: NAV_ENVIRONMENT, exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, {
        timeout: UI_READY,
      });
      await page.getByPlaceholder(ENV_SEARCH).fill(envName, {
        timeout: UI_READY,
      });
      await page
        .getByRole('row')
        .filter({ hasText: envName })
        .getByText(envName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${env}\\b`), {
        timeout: UI_READY,
      });
      // The tab's accessible name carries the scenario count badge
      // (WorkspaceTabLabel), e.g. "Scenarios 2", so match the label prefix.
      await page
        .getByRole('tab', { name: /^Scenarios\b/ })
        .click({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const draftImports = page.getByTestId('draft-imports');
    const review = page.getByTestId('evidence-review');
    const openImportReview = async (id: string) => {
      const responsePromise = page.waitForResponse(
        matchingResponse('GET', importRoute(env, id, 'review/')),
        { timeout: UI_READY },
      );
      await draftImports
        .getByTestId(`draft-import-${id}`)
        .getByRole('button', { name: 'Resume', exact: true })
        .click({ timeout: UI_READY });
      const response = await responsePromise;
      expect(response.status()).toBe(200);
      await expect(review).toBeVisible({ timeout: UI_READY });
      return (await response.json()) as ReviewPayload;
    };
    const closeImportReview = async () => {
      await page
        .locator('.MuiDrawer-paper')
        .filter({ has: review })
        .getByRole('button', { name: 'Close' })
        .click({ timeout: UI_READY });
      await expect(review).toBeHidden({ timeout: UI_READY });
    };

    await test.step('expand Draft imports and cache import B initial review', async () => {
      await expect(draftImports).toBeVisible({ timeout: UI_READY });
      await draftImports
        .getByRole('button', { name: 'Show all (2)', exact: true })
        .click({ timeout: UI_READY });
      await expect(draftImports.getByTestId(`draft-import-${importA}`)).toBeVisible({
        timeout: UI_READY,
      });
      await expect(draftImports.getByTestId(`draft-import-${importB}`)).toBeVisible({
        timeout: UI_READY,
      });

      const initialB = await openImportReview(importB);
      expect(caseBySource(initialB.cases, 'transcript-2').status).toBe('duplicate');
      expect(caseBySource(initialB.cases, 'transcript-3').status).toBe('duplicate');
      await expect(review.getByTestId(`draft-row-${bReject}`)).toContainText(
        BADGE_DUPLICATE,
        { timeout: UI_READY },
      );
      await expect(review.getByTestId(`draft-row-${bMerge}`)).toContainText(
        BADGE_DUPLICATE,
        { timeout: UI_READY },
      );
      await expect(review.getByTestId(`draft-row-${bOwn}`)).not.toContainText(
        BADGE_DUPLICATE,
        { timeout: UI_READY },
      );
      await closeImportReview();
    }, { timeout: 2 * UI_READY });

    await test.step('reject the first drafted case on import A', async () => {
      await openImportReview(importA);
      await review
        .getByTestId(`draft-row-${aReject}`)
        .getByRole('button')
        .click({ timeout: UI_READY });
      const detail = review.getByTestId(`draft-detail-${aReject}`);
      await expect(detail).toBeVisible({ timeout: UI_READY });
      await detail
        .getByRole('button', { name: 'Remove', exact: true })
        .click({ timeout: UI_READY });
      await detail
        .getByPlaceholder(REJECT_PLACEHOLDER)
        .fill('Covered by another import', { timeout: UI_READY });
      const rejected = page.waitForResponse(
        matchingResponse('POST', importRoute(env, importA, 'reject/')),
        { timeout: UI_READY },
      );
      await detail
        .getByRole('button', { name: 'Reject draft', exact: true })
        .click({ timeout: UI_READY });
      expect((await rejected).status()).toBe(200);
      await expect(review.getByTestId(`draft-row-${aReject}`)).toContainText(
        BADGE_REJECTED,
        { timeout: UI_READY },
      );
      await closeImportReview();
    }, { timeout: 2 * UI_READY });

    const afterRejectDb = await readCases([aReject, bReject, bMerge]);
    expect(afterRejectDb[aReject]).toMatchObject({ status: 'rejected' });
    expect(afterRejectDb[bReject]).toMatchObject({
      status: 'pending',
      duplicate_of_id: null,
    });
    expect(afterRejectDb[bMerge]).toMatchObject({
      status: 'duplicate',
      duplicate_of_id: aMerge,
    });

    await test.step('reopen import B without reload and verify Reject refreshed it', async () => {
      const refreshedAfterReject = await openImportReview(importB);
      expect(
        caseBySource(refreshedAfterReject.cases, 'transcript-2').status,
      ).toBe('pending');
      expect(
        caseBySource(refreshedAfterReject.cases, 'transcript-3').status,
      ).toBe('duplicate');
      await expect(review.getByTestId(`draft-row-${bReject}`)).not.toContainText(
        BADGE_DUPLICATE,
        { timeout: UI_READY },
      );
      await expect(review.getByTestId(`draft-row-${bMerge}`)).toContainText(
        BADGE_DUPLICATE,
        { timeout: UI_READY },
      );
      await closeImportReview();
    }, { timeout: 2 * UI_READY });

    await test.step('merge the remaining two drafted cases on import A', async () => {
      // Reject wrote import A directly into the query cache (fresh for 5 s), so
      // reopening import A may serve from cache without a new GET .../review/.
      await draftImports
        .getByTestId(`draft-import-${importA}`)
        .getByRole('button', { name: 'Resume', exact: true })
        .click({ timeout: UI_READY });
      await expect(review).toBeVisible({ timeout: UI_READY });
      await review
        .getByRole('button', { name: 'Merge 2', exact: true })
        .click({ timeout: UI_READY });
      const confirmDialog = page
        .getByRole('dialog')
        .filter({ hasText: 'Merge 2 drafts?' });
      await expect(confirmDialog).toBeVisible({ timeout: UI_READY });
      const merged = page.waitForResponse(
        matchingResponse('POST', importRoute(env, importA, 'merge/')),
        { timeout: UI_READY },
      );
      await confirmDialog
        .getByRole('button', { name: 'Merge 2', exact: true })
        .click({ timeout: UI_READY });
      expect((await merged).status()).toBe(200);
      await expect(review.getByTestId(`draft-row-${aMerge}`)).toContainText(
        BADGE_MERGED,
        { timeout: UI_READY },
      );
      await closeImportReview();
    }, { timeout: 2 * UI_READY });

    const afterMergeDb = await readCases([aKeep, aMerge, bMerge]);
    expect(afterMergeDb[aKeep]).toMatchObject({ status: 'drafted' });
    expect(afterMergeDb[aMerge]).toMatchObject({
      status: 'merged',
      merged_into_id: aKeep,
    });
    expect(afterMergeDb[bMerge]).toMatchObject({
      status: 'duplicate',
      duplicate_of_id: aKeep,
    });

    await test.step('reopen import B without reload and verify Merge refreshed it', async () => {
      const refreshedAfterMerge = await openImportReview(importB);
      expect(
        caseBySource(refreshedAfterMerge.cases, 'transcript-2').status,
      ).toBe('pending');
      expect(
        caseBySource(refreshedAfterMerge.cases, 'transcript-3').status,
      ).toBe('duplicate');

      const detailResponse = page.waitForResponse(
        matchingResponse('GET', importRoute(env, importB, `cases/${bMerge}/`)),
        { timeout: UI_READY },
      );
      await review
        .getByTestId(`draft-row-${bMerge}`)
        .getByRole('button')
        .click({ timeout: UI_READY });
      const resp = await detailResponse;
      expect(resp.status()).toBe(200);
      const detailPayload = (await resp.json()) as CaseDetailPayload;
      await testInfo.attach('import-b-merged-case-detail', {
        contentType: 'application/json',
        body: JSON.stringify(detailPayload),
      });
      expect(detailPayload.duplicate_of).toMatchObject({
        import_id: importA,
        case_id: aKeep,
      });
      await closeImportReview();
    }, { timeout: 2 * UI_READY });
  },
);
