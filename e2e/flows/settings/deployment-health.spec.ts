import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;

test(
  'SET-E2E-018: organization admin views live service checks and deployment capabilities on Settings Deployment health',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SET-E2E-018',
      area: 'settings',
      userGoal:
        'An organization admin opens Settings > Deployment health to inspect core API, authentication stack, analytics store, AI Gateway, and enabled capabilities in one read-only view',
      steps: [
        'verify GET /health/, GET /health/auth/, and GET /api/capabilities/ respond for the deployment',
        'open /dashboard/settings/deployment-health as an organization admin',
        'confirm Deployment health renders service readiness rows, deployment mode, and capability summary',
        'click Refresh checks and confirm the service checks re-run without errors',
      ],
      backendChecks: [
        'GET /health/ returns 200 for the running API server',
        'GET /health/auth/ returns 200 when database, cache, and token crypto are healthy',
        'GET /api/capabilities/ returns 200 with deployment_flavor and features map',
      ],
    }),
  },
  async ({ page, actor }) => {
    test.setTimeout(180_000);

    const coreHealth = await actor.api.request('get', '/health/');
    expect(coreHealth.status).toBe(200);

    const authHealth = await actor.api.request('get', '/health/auth/');
    expect(authHealth.status).toBe(200);

    const capabilities = await actor.api.request<{
      deployment_flavor: string;
      features: Record<string, { allowed: boolean }>;
    }>('get', '/api/capabilities/');
    expect(capabilities.status).toBe(200);
    expect(typeof capabilities.body.deployment_flavor).toBe('string');

    await page.goto('/dashboard/settings/deployment-health', {
      waitUntil: 'domcontentloaded',
    });

    await expect(
      page.getByRole('heading', { level: 1, name: 'Deployment health' }),
    ).toBeVisible({ timeout: UI_READY });

    await expect(page.getByTestId('health-service-core')).toContainText(
      'Healthy',
      { timeout: UI_READY },
    );
    await expect(page.getByTestId('health-service-auth')).toContainText(
      'Healthy',
      { timeout: UI_READY },
    );
    await expect(page.getByTestId('deployment-health-mode')).toBeVisible({
      timeout: UI_READY,
    });

    const refreshCheck = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname.endsWith('/health/') &&
        response.request().method() === 'GET',
      { timeout: UI_READY },
    );
    await page.getByTestId('deployment-health-refresh').click();
    expect((await refreshCheck).status()).toBe(200);
  },
);
