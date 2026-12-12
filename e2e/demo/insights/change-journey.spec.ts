import { openProjectTopics, topicPath, changesPath } from './topics-navigation';
import { fileURLToPath } from 'node:url';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';
import { recordJourney } from './record';
import { seedSourceSessions } from './support-traces';

type ChangeSeed = {
  projectId: string;
  projectName: string;
  runId: string;
  sessions: number;
  topicName: string;
  revisions: string[];
  summaries: string[];
};

type Change = { key: string; before: { label: string }; after: { label: string } };
type Explanation = {
  result: {
    status: string;
    project_id: string;
    request: { metric: { topic_id: string; run_id: string; id: string } };
    result: {
      series: { points: { value: number; n: number }[] };
      change_journey: { transitions: { changes: Change[] }[] };
    };
  };
};

test('Compare a failed deployment with the fix on the same appointment topic', async ({
  page, actor, probe,
}, info) => {
  const seed = runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./change_seed.py', import.meta.url)),
    `change-journey-${seedSuffix()}.py`,
    { SEED_ORG_ID: actor.organizationId, SEED_WORKSPACE_ID: actor.workspaceId },
  ) as ChangeSeed;
  expect(seed.sessions).toBe(900);
  const explanationCount = async () => {
    const [row] = await probe.pg<{ n: number }>(
      `SELECT count(*)::int AS n FROM tracer_why_explanation
        WHERE project_id=$1 AND organization_id=$2 AND workspace_id=$3`,
      [seed.projectId, actor.organizationId, actor.workspaceId],
    );
    return row.n;
  };
  expect(await explanationCount()).toBe(0);
  await seedSourceSessions(actor, probe, seed);
  await signInThroughPage(page, actor);
  await openProjectTopics(page, seed.projectId, seed.projectName);
  await page.getByRole('link', { name: new RegExp(`^${seed.topicName}`) }).first().click();
  await expect(page).toHaveURL(url => url.pathname === topicPath(seed.projectId, 'want', 'reschedule'));
  await expect(page.getByRole('heading', { name: seed.topicName, exact: true }).first()).toBeVisible();
  await expect(page.getByRole('region', { name: 'Resolution rate over time' })).toBeVisible();
  await expect(page.getByRole('slider', { name: 'Inspect daily sessions' }))
    .toHaveAttribute('aria-valuemax', '18');
  const releases = page.getByRole('group', { name: 'Resolution by version' });
  const cards = releases.getByRole('button');
  await expect(cards).toHaveCount(3);
  for (const [index, rate] of [98, 58, 96].entries()) {
    await expect(cards.nth(index)).toContainText(`Service v${index + 1}`);
    await expect(cards.nth(index)).toContainText('300 sessions');
    await expect(cards.nth(index)).toContainText(`${rate}%`);
  }
  // Click through the two changes before the explanation runs. Both the
  // chart and release comparison must already come from the report.
  const days = page.getByRole('slider', { name: 'Inspect daily sessions' });
  await cards.nth(1).click();
  await expect(days).toHaveAttribute('aria-valuenow', '7');
  await cards.nth(2).click();
  await expect(days).toHaveAttribute('aria-valuenow', '13');
  await expect(page.getByRole('columnheader', { name: 'Summary' })).toBeVisible();
  const unresolved = page.getByRole('button', { name: /^unresolved\s*144$/i });
  await unresolved.click();
  await expect(page.getByRole('heading', { name: 'Conversations · 144' })).toBeVisible();
  await expect(page.getByRole('cell', { name: /original booking remained/i }).first()).toBeVisible();
  await page.getByRole('button', { name: 'Clear filter', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Conversations · 900' })).toBeVisible();
  expect(await explanationCount()).toBe(0);
  await page.getByRole('heading', { name: seed.topicName, exact: true }).first()
    .evaluate(node => node.scrollIntoView({ block: 'start' }));
  const stop = process.env.E2E_RECORD_VIDEO === '1' ? await recordJourney(page, info) : null;
  const capture = async (name: string) => {
    await page.mouse.move(0, 0);
    await page.evaluate(async () => {
      await document.fonts.ready;
      await Promise.allSettled(document.getAnimations().filter(a =>
        a.playState === 'running' && Number(a.effect?.getComputedTiming().endTime) <= 1000,
      ).map(a => a.finished));
    });
    const path = info.outputPath(`${name}.png`);
    await page.screenshot({ path, animations: 'disabled', caret: 'hide' });
    await info.attach(name, { path, contentType: 'image/png' });
    if (stop) await page.waitForTimeout(3000); // Reading time for the recording only.
  };

  try {
    await capture('01-appointment-topic');
    await page.getByRole('button', { name: 'Explain change', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Explain this topic' });
    await expect(dialog).toContainText('Saved report sample');
    if (stop) await page.waitForTimeout(1200);
    const started = page.waitForResponse(r =>
      r.request().method() === 'POST' && new URL(r.url()).pathname === '/tracer/why/explanations/');
    await dialog.getByRole('button', { name: 'Start analysis' }).click();
    const response = await started;
    expect(response.status()).toBe(200);
    const id = (await response.json()).result.id as string;
    await expect(page).toHaveURL(url => url.pathname === changesPath(seed.projectId, id));
    const journey = page.getByRole('region', { name: 'Failure and recovery' });
    await expect(journey).toBeVisible({ timeout: 120_000 });
    await journey.evaluate(el => el.scrollIntoView({ block: 'center' }));
    const fail = journey.getByRole('button', { name: /What failed/i });
    const fix = journey.getByRole('button', { name: /What changed at recovery/i });
    await expect(fail).toBeVisible();
    await expect(fix).toBeVisible();
    await fail.click();
    await expect(journey.getByText(seed.summaries[0])).toBeVisible();
    await expect(journey).toContainText('booking.preview');
    await expect(journey).toContainText(seed.revisions[1].slice(0, 8));
    await capture('02-what-failed');
    await fix.click();
    await expect(journey.getByText(seed.summaries[1])).toBeVisible();
    await expect(journey).toContainText('booking.update');
    await expect(journey).toContainText(seed.revisions[2].slice(0, 8));
    await capture('03-what-changed-at-recovery');
    const timeline = page.getByRole('slider', { name: 'Point on the chart' });
    await timeline.press('Home');
    await timeline.press('Enter');
    await expect(fail).toHaveAttribute('aria-pressed','true');
    await timeline.press('End');
    await timeline.press('Enter');
    await expect(fix).toHaveAttribute('aria-pressed','true');
    const examples = journey.getByRole('region', { name: 'Compare sessions' });
    await expect(examples).toContainText('booking.preview');
    await expect(examples).toContainText('booking.update');
    await examples.getByRole('button', { name: 'Compare conversations' }).click();
    await expect(examples.getByText(/Customer: Could you move/)).toHaveCount(2);
    await capture('04-session-evidence');
    const size = page.viewportSize();
    await page.setViewportSize({ width: 2560, height: 1264 });
    await page.getByRole('heading',{level:1, name:'Insights', exact:true}).first().scrollIntoViewIfNeeded();
    const answer = page.getByRole('region',{name:'The answer',exact:true});
    await expect.poll(async () => {
      const box = await answer.boundingBox();
      const evidence = await journey.boundingBox();
      return Boolean(box && evidence && box.x + box.width <= evidence.x &&
        Math.abs(box.y-evidence.y)<8 && evidence.width > 720);
    }).toBe(true);
    await answer.scrollIntoViewIfNeeded();
    await capture('05-wide-investigation');
    if (size) await page.setViewportSize(size);

    // Read from the API again to verify the saved result independently of the UI.
    const { result: detail } = await actor.api.get<Explanation>(`/tracer/why/explanations/${id}/`);
    expect(await explanationCount()).toBe(1);
    expect(detail.status).toBe('completed');
    expect(detail.project_id).toBe(seed.projectId);
    expect(detail.request.metric).toMatchObject({
      topic_id: 'reschedule', run_id: seed.runId, id: 'resolution_rate',
    });
    const points = detail.result.series.points;
    expect(points).toHaveLength(18);
    for (const point of points) expect(point.n).toBe(50);
    const rates = [0, 6, 12].map(start => Math.round(
      points.slice(start, start + 6).reduce((total, point) => total + point.value, 0) / 6,
    ));
    expect(rates).toEqual([98, 58, 96]);
    const transitions = detail.result.change_journey.transitions;
    expect(transitions).toHaveLength(2);
    const tools = ['booking.update', 'booking.preview', 'booking.update'];
    for (const [index, { changes }] of transitions.entries()) {
      for (const [key, labels] of [['code_sha', seed.revisions], ['tool_name', tools]] as const) {
        expect(changes.find(change => change.key === key)).toMatchObject({
          before: { label: labels[index] }, after: { label: labels[index + 1] },
        });
      }
      expect(changes.map(change => change.key)).not.toContain('prompt_version');
      expect(changes.map(change => change.key)).not.toContain('model');
    }
    console.log('Verified deployment and recovery', JSON.stringify({
      sessions: seed.sessions, days: points.length, rates, transitions: transitions.length,
    }));
  } finally {
    await stop?.();
  }
});
