import { openProjectTopics, topicPath, changesPath } from './topics-navigation';
import { fileURLToPath } from 'node:url';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';
import { recordJourney } from './record';
import { seedSourceSessions } from './support-traces';

test('Explain one sampled topic and build a dataset from its failing sessions', async ({
  page, actor, probe,
}, info) => {
  const seed = runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./support_seed.py', import.meta.url)),
    `topic-why-${seedSuffix()}.py`,
    { SEED_ORG_ID: actor.organizationId, SEED_WORKSPACE_ID: actor.workspaceId },
  ) as { runId: string; sessions: number; projectId: string; projectName: string; refunds: number };
  await seedSourceSessions(actor, probe, seed);
  await signInThroughPage(page, actor);
  await openProjectTopics(page, seed.projectId, seed.projectName);
  await page.getByRole('link', { name: /^Refund status/ }).first().click();
  await expect(page).toHaveURL(url => url.pathname === topicPath(seed.projectId, 'want', 'refunds'));
  await expect(page.getByRole('heading', { name: 'Refund status', exact: true }).first()).toBeVisible();
  const stop = process.env.E2E_RECORD_VIDEO === '1' ? await recordJourney(page, info) : null;
  const linger = async()=>{if(stop) await page.waitForTimeout(2200);};
  await linger();
  await page.getByRole('button', { name: 'Explain change', exact: true }).click();
  const explanation = page.getByRole('dialog', { name: 'Explain this topic' });
  await expect(explanation).toContainText('Saved report sample');
  const start = page.waitForResponse(r =>
    r.request().method() === 'POST' && new URL(r.url()).pathname === '/tracer/why/explanations/');
  await explanation.getByRole('button', { name: 'Start analysis' }).click();
  const response = await start;
  expect(response.status()).toBe(200);
  const id = (await response.json()).result.id as string;
  await expect(page).toHaveURL(url => url.pathname === changesPath(seed.projectId, id));
  const evidence = page.getByRole('region', { name: 'Topic evidence' });
  await expect(evidence).toBeVisible({ timeout: 120_000 });
  await expect(evidence).toContainText('Prompt version');
  await expect(evidence).toContainText('v2.3');
  await expect(evidence).toContainText('v2.4');
  await expect(page.getByText('Whole project', { exact: true })).toHaveCount(0);
  const [snapshot] = await probe.pg<{
    topic: string; run: string; points: {n: number; value: number}[];
  }>(
    `SELECT request #>> '{metric,topic_id}' AS topic,
            request #>> '{metric,run_id}' AS run, result #> '{series,points}' AS points
       FROM tracer_why_explanation
      WHERE id=$1 AND project_id=$2 AND organization_id=$3 AND workspace_id=$4 AND status='completed'`,
    [id, seed.projectId, actor.organizationId, actor.workspaceId],
  );
  expect(snapshot.topic).toBe('refunds');
  expect(snapshot.run).toBe(seed.runId);
  expect(snapshot.points).toHaveLength(14);
  expect(snapshot.points.reduce((sum, point) => sum + point.n, 0)).toBe(seed.refunds);
  await page.screenshot({ path: info.outputPath('topic-explanation.png') });
  await linger();
  await evidence.getByRole('link', { name: 'Fix plan' }).click();
  await expect(page).toHaveURL(url =>
    url.pathname === topicPath(seed.projectId, 'want', 'refunds') &&
    url.searchParams.get('run') === seed.runId);
  const plan = page.getByRole('region', { name: 'Close the loop' });
  await expect(plan).toBeVisible();
  await plan.getByRole('button', { name: /Simulate fix/ }).click();
  const simulate = page.getByRole('dialog', { name: 'Simulate fix' });
  await expect(simulate.getByRole('button', { name: 'Choose environment' })).toBeEnabled();
  await linger();
  await simulate.getByRole('button', { name: 'Cancel' }).click();
  await plan.getByRole('button', { name: /Build dataset/ }).click();
  const drawer = page.getByRole('dialog', { name: 'Build dataset' });
  await expect(drawer.getByRole('button', { name: 'Create dataset' })).toBeEnabled();
  await page.screenshot({ path: info.outputPath('dataset-confirmation.png') });
  await linger();
  const created = page.waitForResponse(r =>
    r.request().method() === 'POST' && new URL(r.url()).pathname === '/tracer/dataset/add_to_new_dataset/');
  await drawer.getByRole('button', { name: 'Create dataset' }).click();
  const dataset = await created;
  expect(dataset.ok()).toBe(true);
  const ids = dataset.request().postDataJSON().session_ids as string[];
  expect(ids.length).toBeGreaterThan(0);
  expect(ids.length).toBeLessThanOrEqual(50);
  const [selected] = await probe.pg<{ n: number }>(
    `SELECT count(*)::int AS n FROM tracer_insight_unit
      WHERE run_id=$1 AND category_id='refunds' AND unit_id=ANY($2::text[])
        AND facets->>'outcome' IN ('escalated','unresolved','abandoned','partially_resolved')`,
    [seed.runId, ids],
  );
  expect(selected.n).toBe(ids.length);
  await expect(plan.getByRole('button', { name: /Open dataset/ })).toBeVisible();
  console.log('Verified failing dataset scope',JSON.stringify({selected:ids.length, matching:selected.n}));
  await linger();
  await stop?.();
});
