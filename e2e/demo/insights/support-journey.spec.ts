import { HUB, openProjectTopics, topicPath, changesPath, insightsTabs, hubTab, projectChanges } from './topics-navigation';
import { fileURLToPath } from 'node:url';
import { recordJourney } from './record';
import { seedSourceSessions } from './support-traces';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

let stopRecording: (() => Promise<void>) | undefined;
test.afterEach(async () => {
  const finish = stopRecording;
  stopRecording = undefined;
  if (finish) await finish();
});

interface SupportSeed {
  projectId: string;
  projectName: string;
  report: string;
  configId: string;
  runId: string;
  previousId: string;
  sessions: number;
  refunds: number;
  explanationId: string;
}

// All navigation and reads after the fixture step use the signed-in UI.
// An isolated E2E account lets us exercise licensed screens without starting
// a model run, modifying a production workspace or intercepting any API.
test('Inspect the refund regression across the Topics, Ask and Insights tabs of the Insights hub', async ({
  page, actor, probe,
}, testInfo) => {
  page.setDefaultTimeout(45_000);
  const seed = await test.step('Seed two saved runs in a licensed test organization', async () => {
    const fixture = runSeedScript(
      resolveBackendContainer(),
      fileURLToPath(new URL('./support_seed.py', import.meta.url)),
      `insights-support-${seedSuffix()}.py`,
      { SEED_ORG_ID: actor.organizationId, SEED_WORKSPACE_ID: actor.workspaceId },
    ) as SupportSeed;
    const stats = await probe.pg<{ id: string; sessions: number; days: number }>(
      `SELECT r.id::text AS id, count(u.id)::int AS sessions,
              count(DISTINCT (u.time AT TIME ZONE 'UTC')::date)::int AS days
         FROM tracer_insight_run r JOIN tracer_insight_unit u ON u.run_id=r.id
        WHERE r.config_id=$1 AND r.organization_id=$2 AND r.workspace_id=$3
          AND r.status='completed' AND u.status='done' AND u.included
        GROUP BY r.id ORDER BY r.created_at DESC`,
      [fixture.configId, actor.organizationId, actor.workspaceId],
    );
    expect(stats.map((r) => r.id)).toEqual([fixture.runId, fixture.previousId]);
    for (const row of stats) {
      expect(row.days).toBe(14);
      expect(row.sessions).toBeGreaterThanOrEqual(500);
      expect(row.sessions).toBeLessThanOrEqual(1000);
    }
    expect(stats[0].sessions).toBe(fixture.sessions);
    await testInfo.attach('synthetic-report', {
      body: JSON.stringify({ ...fixture, stats }), contentType: 'application/json',
    });
    return fixture;
  });

  // Same isolated stack provider as flows/insights-hub/ask-run.spec.ts.
  // Only the newly provisioned test actor is configured. No answer is sent.
  await test.step('Enable the test provider for the Ask composer', async () => {
    type Providers = { result: { providers: { provider: string; has_key: boolean }[] } };
    const ready = async () => (await actor.api.get<Providers>('/model-hub/develops/provider-status/'))
      .result.providers.some((p) => p.provider === 'typesafe' && p.has_key);
    if (!(await ready())) {
      await actor.api.post('/model-hub/api-keys/', {
        provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false,
      });
    }
    expect(await ready()).toBe(true);
  });

  if (process.env.E2E_INSIGHTS_TRACES === '1') {
    await test.step('Ingest the matching sessions and verify every ID in ClickHouse', async () => {
      await seedSourceSessions(actor, probe, seed);
    });
  }

  async function capture(name: string) {
    await page.mouse.move(2, 2);
    await expect(page.locator('.MuiSkeleton-root:visible')).toHaveCount(0);
    await expect(page.getByRole('menu')).toHaveCount(0);
    await expect(page.getByRole('listbox')).toHaveCount(0);
    // Let fonts, finite menu/drawer exit transitions, and ResizeObserver's
    // follow-up render finish. A repeating animation must not hold the run.
    await page.evaluate(async () => {
      await document.fonts.ready;
      const paint = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      await paint();
      await Promise.allSettled(document.getAnimations()
        .filter((a) => a.playState === 'running' &&
          Number(a.effect?.getComputedTiming().endTime) <= 1000)
        .map((a) => a.finished));
      await paint();
      await paint();
    });
    const path = testInfo.outputPath(`${name}.png`);
    await page.screenshot({ path, animations: 'disabled', caret: 'hide' });
    await testInfo.attach(name, { path, contentType: 'image/png' });
    // Reading time for the recording only. Assertions control readiness.
    if (stopRecording) await page.waitForTimeout(name.startsWith('01') ? 3500 : 2300);
  }

  const tabs = insightsTabs(page);
  const refundTopic = topicPath(seed.projectId, 'want', 'refunds');
  const project = `${HUB}/${seed.projectId}`;
  const choose = async (label: string, item: string | RegExp) => {
    await page.getByRole('button', { name: new RegExp(`^${label}: `) }).click();
    const menu = page.getByRole('menu', { name: label, exact: true });
    await menu.getByRole('menuitem', { name: item, exact: true }).click();
    await expect(menu).toBeHidden();
  };

  await test.step('Sign in, open Insights and select the support project', async () => {
    await signInThroughPage(page, actor);
    await expect(page).toHaveURL(/\/dashboard\//);
    await openProjectTopics(page, seed.projectId, seed.projectName);
  });

  if (process.env.E2E_RECORD_VIDEO === '1') {
    await expect(page.getByRole('button', { name: 'Compare: Previous report' })).toBeVisible();
    stopRecording = await recordJourney(page, testInfo);
  }

  await test.step('Read the prior report comparison and all 14 daily rates', async () => {
    await expect(page.getByRole('button', { name: 'View: Outcome bars' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Compare: Previous report' })).toBeVisible();
    const attention = page.getByRole('region', { name: 'Worth your attention' });
    await expect(attention.getByRole('heading', { name: 'Refund status' })).toBeVisible();
    await expect(attention.getByRole('slider', { name: 'Resolution rate' })).toHaveAttribute('aria-valuemax', '14');
    await expect(attention).toContainText(/↓\s*\d+(?:\.\d+)? pp/);
    await expect(page.getByRole('link', { name: /^Cancel subscription/ }).first()).toContainText('New');
    const range = page.getByRole('button', { name: /^Time range:/ });
    const tabBar = await tabs.boundingBox();
    await expect(range).toBeVisible();
    expect((await range.boundingBox())!.y).toBeLessThan(tabBar!.y);
    await capture('01-topics');
  });

  await test.step('Compare prompt versions, then inspect the full heatmap', async () => {
    // Split by opens the filter's property picker: None, the suggested
    // properties, then the catalog by category.
    await page.getByRole('button', { name: /^Split by: / }).click();
    const picker = page.getByRole('listbox', { name: 'Split by property' });
    await picker.getByRole('option', { name: /^prompt version/i }).first().click();
    await expect(picker).toBeHidden();
    await expect(page.getByText('v2.3', { exact: true }).first()).toBeVisible();
    await expect(page.getByText('v2.4', { exact: true }).first()).toBeVisible();
    await capture('02-prompt-split');
    await choose('View', 'Heatmap');
    await expect(page.getByRole('button', { name: 'View: Heatmap' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Split by: None' })).toBeVisible();
    await capture('03-heatmap');
  });

  await test.step('Explore the conversation map and inspect the refund cluster', async () => {
    await choose('View', 'Map');
    await expect(hubTab(page, 'Topics')).toHaveAttribute('aria-pressed', 'true');
    await expect(page).toHaveURL(url => url.searchParams.get('view') === 'map');
    const map = page.getByRole('region', { name: 'Conversation map' });
    await expect(map.getByRole('status')).toContainText(`${seed.sessions} mapped`);
    const plot = map.getByRole('group', { name: 'Session clusters' });
    // A map can have its frame before the plot has measured its final width.
    // Require visible clusters and stable SVG geometry across animation frames.
    const plotReady = async () => {
      await expect(plot.getByRole('button', { name: /^Refund status,/ })).toBeVisible();
      await expect.poll(() => plot.evaluate(async (node) => {
        const geometry = () => {
          const svg = node.querySelector('svg');
          if (!svg || svg.clientWidth < 300 || svg.clientHeight < 250) return '';
          return [svg.clientWidth, svg.clientHeight,
            ...Array.from(svg.querySelectorAll('g > circle'), (c) =>
              [c.getAttribute('cx'), c.getAttribute('cy'), c.getAttribute('r')].join(',')),
          ].join('|');
        };
        const before = geometry();
        await new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
        return Boolean(before) && before === geometry();
      })).toBe(true);
    };
    await plotReady();
    await expect(map.getByRole('button', { name: '3D' })).toHaveAttribute('aria-pressed', 'true');
    await capture('04-map');
    if (stopRecording) {
      for (let i = 0; i < 10; i++) await plot.press('ArrowRight', { delay: 55 });
      await plot.press('f');
    }
    await map.getByRole('combobox', { name: 'Colour by' }).click();
    await page.getByRole('option', { name: 'Outcome', exact: true }).click();
    await map.getByRole('combobox', { name: 'Find cluster' }).click();
    await page.getByRole('option', { name: 'Refund status', exact: true }).click();
    const details = map.getByRole('complementary', { name: 'Cluster details' });
    await expect(details).toContainText(`${seed.refunds} sessions`);
    await expect(details).toContainText('Card refunds');
    await plotReady();
    await capture('05-refund-cluster');
    await details.getByRole('button', { name: 'Open topic' }).click();
    await expect(page).toHaveURL(url => url.pathname === refundTopic);
    await expect(page.getByRole('heading', { name: 'Refund status', exact: true }).first()).toBeVisible();
    await expect(page.getByRole('slider', { name: 'Inspect daily sessions' })).toHaveAttribute('aria-valuemax', '14');
    await expect(page.getByRole('columnheader', { name: 'Summary' })).toBeVisible();
    await expect(page.getByRole('cell', { name: /return arrived|track a refund|pending refund/i }).first()).toBeVisible();
    const plan = page.getByRole('region', {name: 'Close the loop'});
    const tiles = plan.getByRole('button', {name: /Create eval|Build dataset|Simulate fix|Watch after release/});
    await expect(tiles).toHaveCount(4);
    const heights = await tiles.evaluateAll(els => els.map(el => el.getBoundingClientRect().height));
    expect(Math.min(...heights)).toBeGreaterThanOrEqual(64);
    expect(new Set(heights).size).toBe(1);
    await capture('06-refund-detail');
  });

  await test.step('Open the Ask composer and prepare a follow-up without starting a model run', async () => {
    await page.getByRole('button', { name: 'Check every session', exact: true }).click();
    await expect(page).toHaveURL(url =>
      url.pathname === `${project}/ask` && url.searchParams.get('unit') === 'sessions' &&
      url.searchParams.has('seed'));
    await expect(hubTab(page, 'Ask')).toHaveAttribute('aria-pressed', 'true');
    const question = page.getByRole('textbox', { name: 'Question 1' });
    await expect(question).toHaveValue(/Refund status/i);
    await question.fill('Did the assistant check the refund status before asking for the order number again?');
    await expect(page.getByTestId('scope-choices-loading')).toBeHidden();
    await expect(page.getByRole('progressbar', { name: 'Counting the sessions' })).toBeHidden();
    // In the hub the button reads "Ask"; what it reads is the size row picked.
    const ask = page.getByTestId('ask-actions').getByRole('button', { name: /^Ask$/ });
    await expect(ask).toBeVisible();
    if (process.env.E2E_INSIGHTS_TRACES === '1') {
      const sizes = page.getByRole('radiogroup', { name: 'How many to read' });
      await expect(sizes).toBeVisible();
      await expect(sizes.getByRole('radio', { checked: true }))
        .toHaveAccessibleName(/^(Every one of the|A random sample of) [1-9][0-9,]*$/);
      await expect(ask).toBeEnabled();
    }
    await capture('07-ask');
  });

  await test.step('Check the saved report and open its findings', async () => {
    await page.goBack();
    await expect(page).toHaveURL(url => url.pathname === refundTopic);
    await page.getByRole('link', { name: new RegExp(`sample of ${seed.sessions}\\b`) }).click();
    await expect(page).toHaveURL(url =>
      url.pathname === `${project}/reports` && url.searchParams.get('run') === seed.runId &&
      url.searchParams.get('report') === seed.configId);
    await expect(hubTab(page, 'Insights')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByRole('link', { name: `Open report ${seed.report}` }))
      .toHaveAttribute('aria-current', 'page');
    await expect(page.getByText(/^Refund resolution fell from/).first()).toBeVisible();
    await expect(page.getByText(/^Checking .* cost…$/)).toHaveCount(0);
    await capture('08-reports');
  });

  await test.step('Review the saved weekly explanations and the computed prompt comparison', async () => {
    const changes = projectChanges(page);
    await expect(changes).toHaveAttribute('href', changesPath(seed.projectId));
    await changes.click();
    await expect(page).toHaveURL(url => url.pathname === changesPath(seed.projectId));
    const card = page.getByTestId('why-list-row').filter({ hasText: /refund resolution/i });
    await expect(card.getByTestId('why-card-spark')).toBeVisible();
    await expect(page.getByTestId('why-card-spark')).toHaveCount(3);
    await capture('09-weekly-changes');
    await card.click();
    await expect(page).toHaveURL(url => url.pathname === changesPath(seed.projectId, seed.explanationId));
    await expect(page.getByTestId('why-headline')).toContainText('Prompt v2.4');
    await expect(page.getByRole('slider', { name: 'Point on the chart' })).toBeVisible();
    await expect(page.getByTestId('why-number-tiles')).toBeVisible();
    await expect(page.getByRole('region', { name: 'What caused how much' })).toBeVisible();
    await capture('10-why-refund-resolution');
  });
});
