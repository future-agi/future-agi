import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { recordRequests, seedProject } from './hub-seed';

// The Topics tab is behind a second flag, topicsTab. The E2E frontend is built with
// VITE_INSIGHTS_HUB=on and VITE_TOPICS_TAB=on (e2e-ci.yml, docker-bake.hcl), so the
// hub shows Topics first. The isolated stack has no Enterprise licence and Topics
// reads Insights reports, so the Topics pages sit behind the Insights upgrade page
// (as INSIGHTSHUB-E2E-001 reads the Reports tab): this flow proves the Topics routes,
// tab row and gate, not the topic list, which Vitest covers. The flag-off fallbacks
// (Topics links landing on Reports) are covered by Vitest only.

// frontend/src/routes/paths.js insightsHub; sections/insights-hub/HubFrame.jsx.
const HUB = '/dashboard/insights';
const TAB_ROW = 'Insights tabs';
// PickProject.jsx, and the Insights upgrade page on a stack with no licence
// (oss-upgrade-gate/constants.js, as INSIGHTSHUB-E2E-001 reads it).
const PICK_TITLE = 'Pick a project';
const INSIGHTS_TITLE = 'Upgrade to use Insights';
// Topics reads Insights reports (sections/insights-hub/topics/topicsApi.js).
const INSIGHTS_API = '/tracer/insights/';
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

async function expectTabs(page: Page, names: string[]): Promise<void> {
  const tabs = page.getByRole('navigation', { name: TAB_ROW }).getByRole('button');
  await ui(tabs).toHaveCount(names.length);
  for (const [i, name] of names.entries()) {
    await ui(tabs.nth(i)).toHaveAttribute('aria-label', new RegExp(`^${name}`));
  }
}

test('INSIGHTSHUB-E2E-003: the hub shows a Topics tab first, behind the Insights gate', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-003', area: 'insights-hub',
    userGoal: 'With Topics turned on, open the hub\'s Topics pick page, a project\'s Topics tab and a project link that names no tab, and see Topics first in the tab row, behind the same Insights gate as Reports',
    steps: ['create an Observe project through the API', 'open the hub\'s Topics pick page',
      'open the project\'s Topics tab by URL', 'open the project\'s hub link with no tab'],
    backendChecks: ['the project row exists in PG tracer_project under the actor org'],
    browserChecks: [
      'the Topics pick page stays on /dashboard/insights/topics with the "pick a project" page and the tab row Topics, Ask, Reports',
      'the project\'s Topics tab stays on its URL, keeping the query string, with the Insights upgrade page and the tab row Topics, Ask, Reports',
      'the project\'s hub link with no tab opens its Topics tab',
      'the browser never requests an Insights endpoint, since the gate denies Insights',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(240_000); // Three UI_READY browser stages share 180 s; API/PG and headroom 60 s.
  page.setDefaultTimeout(UI_READY);
  const insightsRequests = recordRequests(page, INSIGHTS_API);

  const project = await test.step('seed: an Observe project in the actor org',
    async () => (await seedProject(actor, probe, testInfo, 'topics')).id);

  await test.step('UI: the Topics pick page asks for a project, Topics first', async () => {
    await page.goto(`${HUB}/topics`, { waitUntil: 'domcontentloaded' });
    await ui(page).toHaveURL(new RegExp(`${HUB}/topics$`));
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
    await expectTabs(page, ['Topics', 'Ask', 'Reports']);
  });

  await test.step('UI: a project\'s Topics tab opens behind the Insights gate', async () => {
    await page.goto(`${HUB}/${project}/topics?lens=short`, { waitUntil: 'domcontentloaded' });
    await ui(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`${HUB}/${project}/topics\\?lens=short$`));
    await expectTabs(page, ['Topics', 'Ask', 'Reports']);
    await testInfo.attach('topics-tab', { body: await page.screenshot(), contentType: 'image/png' });
  });

  await test.step('UI: a project link with no tab opens Topics', async () => {
    await page.goto(`${HUB}/${project}`, { waitUntil: 'domcontentloaded' });
    await ui(page).toHaveURL(new RegExp(`${HUB}/${project}/topics$`));
    await ui(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toBeVisible();
  });

  await test.step('browser check: nothing read Insights reports', async () => {
    expect(insightsRequests).toEqual([]);
  });
});
