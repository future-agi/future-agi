import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { firstHopOptions } from '../../lib/backend-transport';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Routes and copy pinned from futureagi/simulate/views/harness_environment.py,
// frontend/src/sections/simulate/environments/workspace/workspace.constants.js
// (DRAFTS_COPY.decideNetworkError, REVIEW_COPY.acceptAll, REVIEW_COPY.accepting, REVIEW_COPY.retry),
// and ReviewChangesDrawer.jsx.
const ENVIRONMENTS = '/simulate/api/harness-environments';
const UI_READY = 60_000;
const NETWORK_ERROR_COPY = /Couldn't reach the server, so your decisions may not have been recorded/i;
const MANAGER = {
  id: 'manager',
  name: 'Priya Raman',
  role: 'support manager who approves refunds above $50',
  goal: 'Approve only refunds she can justify',
};
const AUDITOR = {
  id: 'auditor',
  name: 'Rohan Mehta',
  role: 'billing auditor who flags duplicate refund requests',
  goal: 'Flag refunds that duplicate an earlier payout',
};

interface Review {
  drafts: Record<string, { revision: number }>;
  changes: { id: string }[];
}

async function seedPendingReview(actor: { organizationId: string; workspaceId: string; api: { get: <T>(p: string) => Promise<T>; post: <T>(p: string, b: unknown) => Promise<T> } }) {
  const environment = seedHarnessEnvironment({
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
    refunds: 1,
    lookups: 0,
  });
  const base = `${ENVIRONMENTS}/${environment.environmentId}`;
  // Open the environment draft and add a second undecided change through the HTTP API
  // (avoids a second Django container exec per step on top of seedHarnessEnvironment).
  const first = await actor.api.post<{ revision: number }>(`${base}/actors/`, {
    actor: MANAGER,
    expected_revision: 0,
  });
  await actor.api.post(`${base}/actors/`, {
    actor: AUDITOR,
    expected_revision: first.revision,
  });
  const updated = await actor.api.get<Review>(`${base}/drafts/review/`);
  return { environmentId: environment.environmentId, changeCount: updated.changes.length };
}

test('SIM-E2E-100: Accept all shows an inline error on network failure, recovers on Retry, and blocks double submit', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-100',
    area: 'simulate',
    userGoal: 'A builder clicks Accept all in Review changes when the review endpoint fails or times out without CORS headers, sees a clear inline error instead of silent failure, and recovers via Try again without double-submitting',
    steps: [
      'seed an environment with pending draft changes and open Review changes (?reviewChanges=1)',
      'abort the first decisions POST, click Accept all, confirm inline network error and Validate still held',
      'click Try again and confirm all changes become decided and Validate unlocks',
      'on a second seeded environment, let the first decisions POST commit on the server while returning a 504 with no CORS headers, then click Try again and confirm all changes show decided with no second POST',
      'on a third seeded environment, double-click Accept all while the request is delayed and confirm only one POST is sent',
    ],
    backendChecks: [
      'after Retry recovers from an aborted POST, all changes are accepted and Validate is enabled',
      'when the server already committed before a 504 reply, Try again refetches the review and sends zero additional decisions POSTs',
      'double-clicking Accept all while pending sends exactly one decisions POST',
    ],
  }),
}, async ({ page, actor }) => {
  // Three seeded environments (three container execs) plus three UI_READY navigations and actions.
  test.setTimeout(360_000);

  // 1. Aborted request -> inline alert -> Try again resends and unlocks Validate.
  await test.step('aborted decisions POST shows inline alert and recovers on Try again', async () => {
    const { environmentId, changeCount } = await seedPendingReview(actor);
    const decisionsPattern = `**/harness-environments/${environmentId}/drafts/review/decisions/`;
    await page.route(decisionsPattern, (route) => route.abort('failed'), { times: 1 });

    await page.goto(`/dashboard/simulate/environments/${environmentId}?reviewChanges=1`);
    const drawer = page.getByRole('dialog', { name: 'Review changes' });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByText(`0 of ${changeCount} decided`)).toBeVisible({ timeout: UI_READY });

    await drawer.getByRole('button', { name: 'Accept all' }).click();
    await expect(drawer.getByRole('alert')).toContainText(NETWORK_ERROR_COPY, { timeout: UI_READY });
    await expect(drawer.getByText(`0 of ${changeCount} decided`)).toBeVisible();
    await expect(drawer.getByRole('button', { name: /^Validate/ })).toHaveAttribute('aria-disabled', 'true');

    await drawer.getByRole('button', { name: 'Try again' }).click();
    await expect(drawer.getByText(`${changeCount} of ${changeCount} decided`)).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByRole('button', { name: 'Validate' })).not.toHaveAttribute('aria-disabled');
  });

  // 2. Server commits but proxy returns 504 with no CORS headers -> Retry checks server first, no second POST.
  await test.step('504 without CORS after server commit recovers on Try again without a second POST', async () => {
    const { environmentId, changeCount } = await seedPendingReview(actor);
    const decisionsPattern = `**/harness-environments/${environmentId}/drafts/review/decisions/`;
    let decisionPosts = 0;

    await page.route(decisionsPattern, async (route) => {
      decisionPosts += 1;
      if (decisionPosts === 1) {
        // Let the real backend commit the decisions, then reply with a CORS-less 504 like a timed-out proxy.
        await route.fetch(firstHopOptions(route.request(), E2E.apiUrl, {}));
        await route.fulfill({ status: 504, contentType: 'text/html', body: '<html>504 Gateway Time-out</html>' });
        return;
      }
      await route.continue();
    });

    await page.goto(`/dashboard/simulate/environments/${environmentId}?reviewChanges=1`);
    const drawer = page.getByRole('dialog', { name: 'Review changes' });
    await expect(drawer).toBeVisible({ timeout: UI_READY });

    await drawer.getByRole('button', { name: 'Accept all' }).click();
    await expect(drawer.getByRole('alert')).toBeVisible({ timeout: UI_READY });

    await drawer.getByRole('button', { name: 'Try again' }).click();
    await expect(drawer.getByText(`${changeCount} of ${changeCount} decided`)).toBeVisible({ timeout: UI_READY });
    await page.waitForLoadState('networkidle');
    expect(decisionPosts).toBe(1);
    await page.unroute(decisionsPattern);
  });

  // 3. Double-click guard -> button disables immediately so exactly one POST is sent.
  await test.step('double-clicking Accept all sends only one decisions POST', async () => {
    const { environmentId, changeCount } = await seedPendingReview(actor);
    const decisionsPattern = `**/harness-environments/${environmentId}/drafts/review/decisions/`;
    let decisionPosts = 0;
    let releaseFirst: () => void = () => {};
    const gate = new Promise<void>((resolve) => { releaseFirst = resolve; });

    await page.route(decisionsPattern, async (route) => {
      decisionPosts += 1;
      await gate;
      await route.continue();
    });

    await page.goto(`/dashboard/simulate/environments/${environmentId}?reviewChanges=1`);
    const drawer = page.getByRole('dialog', { name: 'Review changes' });
    await expect(drawer).toBeVisible({ timeout: UI_READY });

    const acceptAll = drawer.getByRole('button', { name: 'Accept all' });
    const firstResponse = page.waitForResponse(
      (res) => res.url().includes('/drafts/review/decisions/') && res.request().method() === 'POST',
    );
    await acceptAll.dblclick();
    await expect(drawer.getByRole('button', { name: 'Accepting…' })).toBeDisabled();
    releaseFirst();
    await firstResponse;
    await expect(drawer.getByText(`${changeCount} of ${changeCount} decided`)).toBeVisible({ timeout: UI_READY });
    // Wait for any queued second mutation in the TanStack scope to flush before asserting count.
    await page.waitForLoadState('networkidle');
    expect(decisionPosts).toBe(1);
    await page.unroute(decisionsPattern);
  });
});
