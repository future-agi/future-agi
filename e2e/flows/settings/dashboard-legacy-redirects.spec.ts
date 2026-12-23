import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;

test(
  'SET-E2E-020: legacy dashboard URLs redirect to Keys, Evaluations, and Knowledge base',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SET-E2E-020',
      area: 'settings',
      userGoal:
        'A signed-in organization owner opening legacy /dashboard/settings/keys, /dashboard/evaluate, and /dashboard/knowledge-base links lands on /dashboard/keys, /dashboard/evaluations, and /dashboard/knowledge',
      steps: [
        'open /dashboard/settings/keys and verify redirect to /dashboard/keys with the Keys view visible',
        'open /dashboard/evaluate and /dashboard/evaluate/legacy and verify redirect to /dashboard/evaluations with Evaluations visible',
        'open /dashboard/knowledge-base and /dashboard/knowledge-base/legacy and verify redirect to /dashboard/knowledge with Knowledge base visible',
      ],
      backendChecks: [
        'GET /accounts/key/get_secret_keys/ returns 200 when /dashboard/keys loads after the /dashboard/settings/keys redirect',
      ],
      browserChecks: [
        '/dashboard/settings/keys redirects to /dashboard/keys and renders the Keys heading',
        '/dashboard/evaluate and /dashboard/evaluate/* redirect to /dashboard/evaluations and render the Evaluations heading',
        '/dashboard/knowledge-base and /dashboard/knowledge-base/* redirect to /dashboard/knowledge and render the Knowledge base heading',
      ],
    }),
  },
  async ({ page }) => {
    test.setTimeout(180_000);

    await test.step('/dashboard/settings/keys redirects to /dashboard/keys', async () => {
      const keysList = page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname.endsWith('/accounts/key/get_secret_keys/') &&
          response.request().method() === 'GET',
        { timeout: UI_READY },
      );
      await page.goto('/dashboard/settings/keys', { waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(/\/dashboard\/keys$/, { timeout: UI_READY });
      expect((await keysList).status()).toBe(200);
      await expect(
        page.getByRole('heading', { level: 1, name: 'Keys', exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    });

    await test.step('/dashboard/evaluate and /dashboard/evaluate/* redirect to /dashboard/evaluations', async () => {
      await page.goto('/dashboard/evaluate', { waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(/\/dashboard\/evaluations$/, { timeout: UI_READY });
      await expect(
        page.getByRole('heading', { level: 1, name: 'Evaluations', exact: true }),
      ).toBeVisible({ timeout: UI_READY });

      await page.goto('/dashboard/evaluate/legacy', { waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(/\/dashboard\/evaluations$/, { timeout: UI_READY });
      await expect(
        page.getByRole('heading', { level: 1, name: 'Evaluations', exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    });

    await test.step('/dashboard/knowledge-base and /dashboard/knowledge-base/* redirect to /dashboard/knowledge', async () => {
      await page.goto('/dashboard/knowledge-base', { waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(/\/dashboard\/knowledge$/, { timeout: UI_READY });
      await expect(
        page.getByRole('heading', { level: 1, name: 'Knowledge base', exact: true }),
      ).toBeVisible({ timeout: UI_READY });

      await page.goto('/dashboard/knowledge-base/legacy', { waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(/\/dashboard\/knowledge$/, { timeout: UI_READY });
      await expect(
        page.getByRole('heading', { level: 1, name: 'Knowledge base', exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    });
  },
);
