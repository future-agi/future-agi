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
const AGENT_STILL_CALLS = "Your agent still calls it, so the world won't answer and those calls fail. Keep it unless you're testing that.";
const REMOVE_ANYWAY = 'Remove anyway';
// A removed item keeps its row, marked Removed, with its own Undo (REVIEW_COPY.removed).
const REMOVED = 'Removed';
// Rule buttons name the rule by its place: REVIEW_COPY.editNamed(REVIEW_COPY.ruleN(1)).
const EDIT_FIRST_RULE = 'Edit rule 1';
const SAVE = 'Save';
const RULE_FIELD = 'Rule';
// MAX_RULE_LENGTH and REVIEW_COPY.ruleTooLong in the same file; the API's own limit is
// futureagi/simulate/serializers/harness_design_review.py (text max_length=2000).
const MAX_RULE_LENGTH = 2000;
const RULE_TOO_LONG = `A rule can be at most ${MAX_RULE_LENGTH} characters`;
// Rule id and text from e2e/lib/design-review-seed.ts (CONTRACT.hard_constraints[0]), numbered by
// futureagi/simulate/services/harness_design_contract.py (_numbered, prefix "rule").
const RULE_ID = 'rule-1';
const RULE_TEXT = 'Run check_otp before any refund';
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
  rules: { id: string; text: string; edited: boolean }[];
  edits: { op: string; kind: string; id: string }[];
}

interface StoredReview {
  status: string;
  edits: { op: string; kind: string; id: string; text?: string }[];
  approved_contract_key: string;
  reviewed_contract_key: string;
}

test('SIM-E2E-051: a person reviews a read design, removes and restores items, rewords a rule, then approves what is on screen', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-051', area: 'simulate',
    userGoal: 'A developer reviews the design read from their agent, takes out a tool the test world should not '
      + 'have, puts back a use case removed by mistake, rewords a rule, and approves the design they see so the '
      + 'build starts from it',
    steps: ['seed an environment whose read design waits for approval (e2e/lib/design-review-seed.ts)',
            'open the environment', 'remove the Change address use case from the design',
            'remove the notify tool from the design',
            'undo removing Change address on its own row',
            'read the design again (GET harness-environments/<id>/design-review/)',
            'reword the first rule past 2000 characters, then to a shorter wording, and save it',
            'read the design again (GET harness-environments/<id>/design-review/)',
            'approve and build'],
    backendChecks: ['after the undo the design holds only the notify removal',
                    'the review is approved with the notify removal and the saved rewording of rule-1',
                    'the approved design is stored on the environment, apart from the copy the review opened with',
                    'the design read back after approval marks notify removed, holds the new rule-1 wording, '
                      + 'and is approved'],
    browserChecks: ['removing an agent-called tool warns before confirming with Remove anyway',
                    'notify stays in its place, marked Removed, with its own Undo instead of Remove',
                    'both removals show on their own rows, each with its own Undo',
                    'undoing the first removal brings Change address back and leaves notify with its own Undo',
                    'a rule over 2000 characters says so, keeps every character, and cannot be saved',
                    'approve sends the revision the page shows'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  const name = `e2e-design-review-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const seed = seedDesignReview({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, name });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify(seed) });
  const reviewPath = `${ENVIRONMENTS}/${seed.environmentId}/design-review/`;
  const reworded = `${RULE_TEXT}, checked by ${name}`;
  await testInfo.attach('minted', { contentType: 'application/json', body: JSON.stringify({ reworded }) });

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
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByText(AGENT_STILL_CALLS, { exact: true })).toBeVisible({ timeout: UI_READY });
    await dialog.getByRole('button', { name: REMOVE_ANYWAY, exact: true }).click({ timeout: UI_READY });
    await expect(dialog).toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByRole('button', { name: removeNamed('notify') })).toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByRole('button', { name: removeNamed('issue_refund') }).first())
      .toBeVisible({ timeout: UI_READY });
    await expect.poll(async () => (await removedListed()).sort(), { timeout: UI_READY })
      .toEqual([undoRemoving(USE_CASE), undoRemoving('notify')].sort());
    // The innermost box holding both the Undo and the Removed mark: notify's own chip or row.
    const notifyRow = page.locator('div')
      .filter({ has: page.getByRole('button', { name: undoRemoving('notify'), exact: true }) })
      .filter({ has: page.getByText(REMOVED, { exact: true }) })
      .last();
    await expect(notifyRow.getByText(REMOVED, { exact: true })).toBeVisible({ timeout: UI_READY });
  });

  await test.step('browser: undo the first removal on its own row', async () => {
    await page.getByRole('button', { name: undoRemoving(USE_CASE) }).click({ timeout: UI_READY });
    await expect.poll(removedListed, { timeout: UI_READY }).toEqual([undoRemoving('notify')]);
    await expect(useCaseRemove).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: removeNamed('notify') })).toHaveCount(0, { timeout: UI_READY });
  });

  const undone = await actor.api.get<Review>(reviewPath);
  await testInfo.attach('review-after-undo', { contentType: 'application/json', body: JSON.stringify(undone) });

  await test.step('api: after the undo the design holds only the notify removal', async () => {
    expect(undone.edits.map(({ op, kind, id }) => ({ op, kind, id })))
      .toEqual([{ op: 'remove', kind: 'tool', id: 'notify' }]);
  });

  await test.step('browser: an over-long rule is refused on the page, a shorter one is saved', async () => {
    await page.getByRole('button', { name: EDIT_FIRST_RULE, exact: true }).click({ timeout: UI_READY });
    const field = page.getByRole('textbox', { name: RULE_FIELD, exact: true });
    await expect(field).toHaveValue(RULE_TEXT, { timeout: UI_READY });
    const tooLong = 'x'.repeat(MAX_RULE_LENGTH + 1);
    await field.fill(tooLong);
    await expect(field).toHaveValue(tooLong);
    await expect(page.getByText(RULE_TOO_LONG, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: SAVE, exact: true })).toBeDisabled();

    await field.fill(reworded);
    await expect(page.getByText(RULE_TOO_LONG, { exact: true })).toHaveCount(0);
    const saved = page.waitForResponse((r) => r.url().endsWith(`${reviewPath}edits/`)
      && r.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('button', { name: SAVE, exact: true }).click();
    const response = await saved;
    expect(response.request().postDataJSON()).toEqual({ op: 'edit', kind: 'rule', id: RULE_ID, text: reworded });
    expect(response.ok()).toBe(true);
    await expect(page.getByText(reworded, { exact: true })).toBeVisible({ timeout: UI_READY });
  });

  const shown = await actor.api.get<Review>(reviewPath);
  await testInfo.attach('review-before-approve', { contentType: 'application/json', body: JSON.stringify(shown) });

  await test.step('browser: approve sends the revision on screen', async () => {
    const approved = page.waitForResponse((r) => r.url().endsWith(`${reviewPath}approve/`)
      && r.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('button', { name: APPROVE }).click({ timeout: UI_READY });
    const response = await approved;
    expect(response.request().postDataJSON()).toEqual({ revision: shown.revision });
    expect(response.status()).toBe(200);
  });

  await test.step('storage: the review is approved with both changes and its own stored design', async () => {
    const rows = await probe.pg<{ review: StoredReview; stored: boolean }>(
      `SELECT j.payload->'metadata'->'design_review' AS review, a.id IS NOT NULL AS stored FROM ${JOBS_TABLE} j
         LEFT JOIN simulate_code_archive a ON a.organization_id = j.organization_id AND a.workspace_id = j.workspace_id
          AND NOT a.deleted AND a.repository = j.payload->'source'->>'repository' AND a.commit_sha = j.payload->'source'->>'commit_sha'
        WHERE j.id = $1`,
      [seed.environmentId],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].stored, 'the approved build pins a stored source in its workspace').toBe(true);
    const { review } = rows[0];
    expect(review.status).toBe('approved');
    expect(review.edits.map(({ op, kind, id, text }) => ({ op, kind, id, text })))
      .toEqual([{ op: 'remove', kind: 'tool', id: 'notify', text: undefined },
                { op: 'edit', kind: 'rule', id: RULE_ID, text: reworded }]);
    const prefix = `environment-contracts/${actor.organizationId}/${seed.environmentId}/`;
    expect(review.approved_contract_key.startsWith(prefix)).toBe(true);
    expect(review.reviewed_contract_key.startsWith(prefix)).toBe(true);
    expect(review.approved_contract_key).not.toBe(review.reviewed_contract_key);
  });

  await test.step('api: the design reads back approved with notify removed and rule-1 reworded', async () => {
    const after = await actor.api.get<Review>(reviewPath);
    expect(after.status).toBe('approved');
    expect(after.tools.filter((tool) => tool.removed).map((tool) => tool.name)).toEqual(['notify']);
    expect(after.rules.filter((rule) => rule.edited).map(({ id, text }) => ({ id, text })))
      .toEqual([{ id: RULE_ID, text: reworded }]);
    expect(after.revision).not.toBe(shown.revision);
  });
});
