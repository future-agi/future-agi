import { changesPath } from './topics-navigation';
import { request } from '@playwright/test';
import { E2E } from '../../lib/env';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { recordJourney } from './record';

const HOUR = 3_600_000;
const EXPLANATIONS = '/tracer/why/explanations/';

test('Open project changes from Observe, return, and analyze the span error graph', async ({
  actor, probe, page,
}, info) => {
  // One project in the isolated licensed organization. The middle six
  // hours fail. No release notes or saved explanations are preloaded.
  const { result: project } = await actor.api.post<{ result: { project_id: string; name: string } }>(
    '/tracer/project/',
    { name: 'Appointment routing', trace_type: 'observe', model_type: 'GenerativeLLM' },
  );
  const id = project.project_id;
  const top = Math.floor(Date.now() / HOUR) * HOUR;
  const start = new Date(top - 24 * HOUR).toISOString();
  const end = new Date(top).toISOString();
  const req = await request.newContext();
  try {
    for (let i = 0; i < 18; i++) {
      const at = BigInt(top - (19 - i) * HOUR + HOUR / 2) * 1_000_000n;
      const error = i >= 6 && i < 12 ? { code: 2 as const } : undefined;
      const tier = i < 6 ? 0 : i < 12 ? 1 : 2;
      const markers = {
        'git.commit.sha': ['7c4e9d21','1e5b7a4f','b91d30c8'][tier].repeat(5),
        'config.version': 'route-' + (tier + 1),
        'gen_ai.response.model': tier === 1 ? 'booking-pro' : 'booking-lite',
      };
      await sendTrace(req, {
        rootAttributes: markers, childAttributes: markers,
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
        projectName: project.name, resourceAttributes: { project_type: 'observe' },
        startTimeUnixNano: at, endTimeUnixNano: at + 50_000_000n,
        rootStatus: error, childStatus: error,
      });
    }
  } finally {
    await req.dispose();
  }
  await expect.poll(async () => {
    const [row] = await probe.ch<{ n: string; errors: string }>(
      `SELECT count() AS n, countIf(status = 'ERROR') AS errors FROM spans FINAL
        WHERE project_id={project:UUID} AND is_deleted=0`,
      { project: id },
    );
    return [Number(row.n), Number(row.errors)];
  }, POLL.SPAN_VISIBLE).toEqual([36, 12]);

  await signInThroughPage(page, actor);
  // A bookmarked graph has a fixed 24-hour range. Going back from the
  // whole-project list must preserve the original Observe view.
  const params = new URLSearchParams({
    tab: 'traces',
    selectedTab: 'spans',
    primarySpanDateFilter: JSON.stringify({ dateOption: 'Custom', dateFilter: [start, end] }),
  });
  const observe = `/dashboard/observe/${id}/llm-tracing`;
  const list = changesPath(id);
  const starts: string[] = [];
  page.on('request', r => {
    if (r.method() === 'POST' && new URL(r.url()).pathname === EXPLANATIONS) starts.push(r.url());
  });
  await page.goto(`${observe}?${params}`, { waitUntil: 'domcontentloaded' });
  const projectChanges = page.getByRole('link', { name: 'Project changes', exact: true });
  await expect(projectChanges).toHaveAttribute('href', list);
  await expect(projectChanges).toHaveAttribute('aria-description', /View filters do not apply/);
  const picker = page.getByTestId('graph-metric-picker-trigger').first();
  await expect(picker).toBeVisible();
  const stop = process.env.E2E_RECORD_VIDEO === '1' ? await recordJourney(page, info) : null;
  const capture = async (name: string) => {
    await page.mouse.move(0, 0);
    await page.evaluate(() => document.fonts.ready.then(() => undefined));
    const path = info.outputPath(`${name}.png`);
    await page.screenshot({ path, caret: 'hide', animations: 'disabled' });
    await info.attach(name, { path, contentType: 'image/png' });
    if (stop) await page.waitForTimeout(2200); // Reading time only.
  };
  try {
    await projectChanges.click();
    await expect(page).toHaveURL(new RegExp(`${list}$`));
    await expect(page.getByRole('heading', { name: 'What changed this week' })).toBeVisible();
    await expect(page.getByText('Whole project · Observe filters do not apply')).toBeVisible();
    const back = page.getByRole('button', { name: 'Back to Observe' });
    await expect(back).toBeVisible();
    await capture('01-project-changes');
    await back.click();
    await expect(page).toHaveURL(url =>
      url.pathname === observe && url.searchParams.get('selectedTab') === 'spans');
    await expect(projectChanges).toHaveAttribute('href', list);
    await picker.click();
    await page.getByPlaceholder('Search metrics...').fill('Error Rate');
    await page.getByRole('button', { name: /^Error Rate\b/i }).click();
    await expect(picker).toHaveText(/Error Rate/i);
    const explain = page.getByRole('button', { name: 'Explain change', exact: true });
    await expect(explain).toBeVisible();
    await capture('02-span-error-graph');
    await explain.click();
    const dialog = page.getByRole('dialog', { name: 'Explain graph change' });
    await expect(dialog).toContainText(/Error Rate/i);
    await expect(dialog).toContainText('Spans · Hourly UTC buckets');
    await capture('03-confirm-graph-scope');
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toBeHidden();
    expect(starts).toHaveLength(0);

    await explain.click();
    const created = page.waitForResponse(r =>
      r.request().method() === 'POST' && new URL(r.url()).pathname === EXPLANATIONS);
    await dialog.getByRole('button', { name: 'Start analysis' }).click();
    const response = await created;
    expect(response.status()).toBe(200);
    expect(response.request().postDataJSON()).toEqual({
      project_id: id, metric: { type: 'system_metric', id: 'error_rate' }, start, end, bucket: 'hour',
    });
    const explanationId = (await response.json()).result.id as string;
    await expect(page).toHaveURL(url => url.pathname === changesPath(id, explanationId));
    await expect(page.getByRole('region', { name: 'The answer' })).toBeVisible({ timeout: 150_000 });
    await expect(page.getByRole('heading', { level: 2, name: /error rate/i })).toBeVisible();
    const detail = await actor.api.get<{
      result: {
        project_id: string;
        status: string;
        result: { series: { points: { value: number }[] } };
      };
    }>(`${EXPLANATIONS}${explanationId}/`);
    expect(detail.result).toMatchObject({ project_id: id, status: 'completed' });
    expect(detail.result.result.series.points.map(point => point.value)).toEqual(
      Array.from({ length: 18 }, (_, i) => i >= 6 && i < 12 ? 100 : 0),
    );
    expect(starts).toHaveLength(1);
    const changes = page.getByRole('region', {name: 'Failure and recovery'});
    await expect(changes).toContainText('1e5b7a4f');
    await expect(changes).toContainText('booking-pro');
    await expect(changes).toContainText('route-2');
    await capture('04-observe-analysis');
    await changes.getByRole('button', {name:'What changed at recovery'}).click();
    await expect(changes).toContainText('b91d30c8');
    await expect(changes).toContainText('booking-lite');
    await expect(changes).toContainText('route-3');
    await capture('05-observe-recovery');
    await page.getByRole('link', {name:'Back to Observe'}).click();
    await expect(page).toHaveURL(url=>url.pathname === observe && url.searchParams.get('selectedTab')==='spans');
  } finally {
    await stop?.();
  }
});
