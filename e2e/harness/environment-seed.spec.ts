import { test, expect } from '../lib/fixtures';
import { seedEnvironment } from '../lib/environment-seed';

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;

// lib/environment-seed.ts stands in for a builder build. Prove what a flow relies on:
// the job is a completed environment with a default version pair, in the actor's
// workspace, and its Scenarios tab opens and lists exactly the seeded scenarios.
test('a seeded environment is built, versioned and opens on its Scenarios tab', async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(120_000);
  const name = `e2e-env-seed-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const seeded = seedEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, name });
  await testInfo.attach('environment-seed', { contentType: 'application/json', body: JSON.stringify(seeded) });

  const jobs = await probe.pg<{ state: string; name: string; workspace_id: string; stored: boolean;
    environment_version_id: string | null; suite_version_id: string | null }>(
    `SELECT j.state, j.name, j.workspace_id::text, j.environment_version_id::text, j.suite_version_id::text,
            a.id IS NOT NULL AS stored
       FROM simulate_hosted_harness_job j LEFT JOIN simulate_code_archive a
         ON a.organization_id = j.organization_id AND a.workspace_id = j.workspace_id AND NOT a.deleted
        AND a.repository = j.payload->'source'->>'repository' AND a.commit_sha = j.payload->'source'->>'commit_sha'
      WHERE j.id = $1`, [seeded.environmentId]);
  expect(jobs).toEqual([{
    state: 'completed',
    stored: true,
    name,
    workspace_id: actor.workspaceId,
    environment_version_id: seeded.environmentVersionId,
    suite_version_id: seeded.suiteVersionId,
  }]);

  await page.goto(`/dashboard/simulate/environments/${seeded.environmentId}?tab=scenarios`);
  await expect(page.getByText(name).first()).toBeVisible({ timeout: UI_READY });
  for (const scenario of seeded.scenarioNames) {
    await expect(page.getByRole('row').filter({ hasText: scenario })).toHaveCount(1, { timeout: UI_READY });
  }
});
