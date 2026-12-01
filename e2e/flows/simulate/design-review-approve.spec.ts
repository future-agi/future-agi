// Not yet proven: written without a managed run or a fallibility proof (the local e2e stack could not run).
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedDesignReview } from '../../lib/design-review-seed';

// Browser-side waits: one navigation's or one click's first paint, not a stage.
const UI_READY = 60_000;
// Path from futureagi/simulate/views/harness_environment.py (design_review, approve_design).
const ENVIRONMENTS = '/simulate/api/harness-environments';
// Button and line copy from frontend/.../designReview/designReview.constants.js (REVIEW_COPY).
const APPROVE = 'Approve and build';
const removeNamed = (name: string) => `Remove ${name}`;
const removedFromPlan = (name: string) => `${name} was removed from the plan.`;
const REMOVE = 'Remove';
const undoRemoving = (label: string) => `Undo removing ${label}`;
// The third of CONTRACT.real_use_cases in e2e/lib/design-review-seed.ts.
const USE_CASE = 'Change address';
// Table from futureagi/simulate/models/hosted_harness.py (HostedHarnessJob.Meta.db_table).
const JOBS_TABLE = 'simulate_hosted_harness_job';

interface Review {
  status: string;
  revision: string;
  tools: { id: string; name: string; removed: boolean }[];
  edits: { op: string; kind: string; id: string }[];
}

interface StoredReview {
  status: string;
  edits: { op: string; kind: string; id: string }[];
  approved_contract_key: string;
  reviewed_contract_key: string;
}

test('SIM-E2E-051: a person reviews a read design, removes and restores items, then approves what is on screen', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-051', area: 'simulate',
    userGoal: 'A developer reviews the design read from their agent, takes out a tool the test world should not '
      + 'have, puts back a use case removed by mistake, and approves the design they see so the build starts from it',
    steps: ['seed an environment whose read design waits for approval (e2e/lib/design-review-seed.ts)',
            'open the environment', 'remove the Change address use case from the design',
            'remove the notify tool from the design',
            'undo removing Change address from the Removed list',
            'read the design again (GET harness-environments/<id>/design-review/)',
            'approve and build'],
    backendChecks: ['after the undo the design holds only the notify removal',
                    'the review is approved with one edit that removes notify',
                    'the approved design is stored on the environment, apart from the copy the review opened with',
                    'the design read back after approval marks notify removed and is approved'],
    browserChecks: ['notify leaves the design and the page says once that it was removed',
                    'the Removed list shows both removals, each with its own Undo',
                    'undoing the first removal brings Change address back and leaves notify listed with its own Undo',
                    'approve sends the revision the page shows'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  const name = `e2e-design-review-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const seed = seedDesignReview({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, name });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify(seed) });
  const reviewPath = `${ENVIRONMENTS}/${seed.environmentId}/design-review/`;

  const useCaseRemove = page.locator('div')
    .filter({ has: page.getByText(USE_CASE, { exact: true }) })
    .filter({ has: page.getByRole('button', { name: REMOVE, exact: true }) })
    .filter({ hasNot: page.getByRole('button', { name: /^Undo removing / }) })
    .last()
    .getByRole('button', { name: REMOVE, exact: true });
  const removedUndos = page.getByRole('button', { name: /^Undo removing / });
  const removedListed = () => removedUndos.evaluateAll(
    (buttons) => buttons.map((button) => button.getAttribute('aria-label')),
  );

  await test.step('browser: remove the Change address use case', async () => {
    await page.goto(`/dashboard/simulate/environments/${seed.environmentId}`);
    await useCaseRemove.click({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: undoRemoving(USE_CASE) })).toBeVisible({ timeout: UI_READY });
    await expect(useCaseRemove).toHaveCount(0, { timeout: UI_READY });
  });

  await test.step('browser: remove notify from the design', async () => {
    await page.getByRole('button', { name: removeNamed('notify') }).click({ timeout: UI_READY });
    const removedLine = page.getByText(removedFromPlan('notify'));
    await expect(removedLine).toHaveCount(1, { timeout: UI_READY });
    await expect(removedLine).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: removeNamed('notify') })).toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByRole('button', { name: removeNamed('issue_refund') }).first())
      .toBeVisible({ timeout: UI_READY });
    await expect.poll(removedListed, { timeout: UI_READY })
      .toEqual([undoRemoving(USE_CASE), undoRemoving('notify')]);
  });

  await test.step('browser: undo the first removal from the Removed list', async () => {
    await page.getByRole('button', { name: undoRemoving(USE_CASE) }).click({ timeout: UI_READY });
    await expect.poll(removedListed, { timeout: UI_READY }).toEqual([undoRemoving('notify')]);
    await expect(useCaseRemove).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: removeNamed('notify') })).toHaveCount(0, { timeout: UI_READY });
  });

  const shown = await actor.api.get<Review>(reviewPath);
  await testInfo.attach('review-before-approve', { contentType: 'application/json', body: JSON.stringify(shown) });

  await test.step('api: after the undo the design holds only the notify removal', async () => {
    expect(shown.edits.map(({ op, kind, id }) => ({ op, kind, id })))
      .toEqual([{ op: 'remove', kind: 'tool', id: 'notify' }]);
  });

  await test.step('browser: approve sends the revision on screen', async () => {
    const approved = page.waitForResponse((r) => r.url().endsWith(`${reviewPath}approve/`)
      && r.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('button', { name: APPROVE }).click({ timeout: UI_READY });
    const response = await approved;
    expect(response.request().postDataJSON()).toEqual({ revision: shown.revision });
    expect(response.status()).toBe(200);
  });

  await test.step('storage: the review is approved with the notify removal and its own stored design', async () => {
    const rows = await probe.pg<{ review: StoredReview }>(
      `SELECT payload->'metadata'->'design_review' AS review FROM ${JOBS_TABLE} WHERE id = $1`,
      [seed.environmentId],
    );
    expect(rows).toHaveLength(1);
    const { review } = rows[0];
    expect(review.status).toBe('approved');
    expect(review.edits.map(({ op, kind, id }) => ({ op, kind, id })))
      .toEqual([{ op: 'remove', kind: 'tool', id: 'notify' }]);
    const prefix = `environment-contracts/${actor.organizationId}/${seed.environmentId}/`;
    expect(review.approved_contract_key.startsWith(prefix)).toBe(true);
    expect(review.reviewed_contract_key.startsWith(prefix)).toBe(true);
    expect(review.approved_contract_key).not.toBe(review.reviewed_contract_key);
  });

  await test.step('api: the design reads back approved with notify removed', async () => {
    const after = await actor.api.get<Review>(reviewPath);
    expect(after.status).toBe('approved');
    expect(after.tools.filter((tool) => tool.removed).map((tool) => tool.name)).toEqual(['notify']);
    expect(after.revision).not.toBe(shown.revision);
  });
});
