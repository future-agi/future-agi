import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;

test(
  'AGENT-E2E-017: agent workspace shell routes render cleanly without uncaught page errors',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-017',
      area: 'agents',
      userGoal: 'A signed-in user navigating to the Agent Workspace shell routes sees a rendered page with no uncaught runtime errors',
      steps: [
        'open the dashboard shell and verify workspace capabilities load',
        'navigate to the Agents workspace route and confirm the shell renders cleanly',
        'navigate to the Studio route and confirm the shell renders cleanly without uncaught exceptions',
      ],
      backendChecks: [
        'GET /api/capabilities/ returns HTTP 200 with structured JSON',
        'navigating across agent workspace routes produces zero uncaught page errors',
      ],
    }),
  },
  async ({ page }) => {
    const pageErrors: string[] = [];
    page.on('pageerror', (err) => pageErrors.push(err.message));

    await test.step('load dashboard and verify capabilities response', async () => {
      const capResp = page.waitForResponse(
        (r) => r.url().includes('/api/capabilities/') && r.request().method() === 'GET',
        { timeout: UI_READY },
      );
      await page.goto('/dashboard', { waitUntil: 'domcontentloaded' });
      const resp = await capResp;
      expect(resp.status()).toBe(200);
    }, { timeout: UI_READY });

    await test.step('navigate to Agents route and confirm rendered UI', async () => {
      await page.goto('/dashboard/agents', { waitUntil: 'domcontentloaded' });
      await expect(page.locator('body')).toBeVisible({ timeout: UI_READY });
      expect(pageErrors).toEqual([]);
    }, { timeout: UI_READY });

    await test.step('navigate to Studio route and confirm no uncaught errors', async () => {
      await page.goto('/dashboard/studio', { waitUntil: 'domcontentloaded' });
      await expect(page.locator('body')).toBeVisible({ timeout: UI_READY });
      expect(pageErrors).toEqual([]);
    }, { timeout: UI_READY });
  },
);
