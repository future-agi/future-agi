import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { recordRequests, seedProject } from './hub-seed';

// The Topics tab is behind a second flag, topicsTab. The E2E frontend runs with
// VITE_INSIGHTS_HUB=on and VITE_TOPICS_TAB=on, passed at container start (e2e-ci.yml job env ->
// docker-compose.e2e.yml / docker-compose.standalone-e2e.yml -> frontend/docker-entrypoint.sh),
// so the hub shows Topics first. The isolated stack has no Enterprise licence and Topics
// reads Insights reports, so the Topics pages sit behind the Insights upgrade page
// (as INSIGHTSHUB-E2E-001 reads the Reports tab): this flow proves the Topics routes,
// tab row and gate, not the topic list, which Vitest covers. The flag-off fallbacks
// (Topics links landing on Reports) are covered by Vitest only.
// The flow signs in through the sign-in page as a customer without the licence and reaches each page
// from the sidebar, a project card and the tab row. No click on this stack writes ?lens= or opens a
// topic page (only Topics pages inside the Insights gate do), so those links are covered by Vitest only.

// frontend/src/routes/paths.js insightsHub; sections/insights-hub/HubFrame.jsx.
const HUB = '/dashboard/insights';
const TAB_ROW = 'Insights tabs';
// PickProject.jsx, and the Insights upgrade page on a stack with no licence
// (oss-upgrade-gate/constants.js, as INSIGHTSHUB-E2E-001 reads it).
const PICK_TITLE = 'Pick a project';
const INSIGHTS_TITLE = 'Upgrade to use Insights';
// Topics reads Insights reports (sections/insights-hub/topics/topicsApi.js).
const INSIGHTS_API = '/tracer/insights/';
// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path insightsHub.root),
// named by its title, with the Enterprise mark after it. Locator as hub.spec.ts openHubFromNav.
const NAV_ITEM = /^Insights/;
// insights-hub/PickProject.jsx ProjectCards: <ul aria-label="Projects">; each card is a link named by
// aria-label={project.name}.
const PROJECTS = 'Projects';
// HubFrame.jsx TAB_META: Ask needs Instant eval; FixedTab names a denied tab "<label>, Enterprise feature".
const ASK_TAB = 'Ask, Enterprise feature';
// oss-upgrade-gate/constants.js: the Instant eval upgrade page, as INSIGHTSHUB-E2E-001 reads it.
const INSTANT_EVAL_TITLE = 'Upgrade to use Instant eval';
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
    userGoal: 'With Topics turned on, open Insights from the sidebar to the Topics pick page, open a project\'s Topics tab from its card, and come back to that project from the sidebar after leaving it on Ask, seeing Topics first in the tab row, behind the same Insights gate as Reports',
    steps: ['create an Observe project through the API', 'sign in through the sign-in page',
      'open Insights from the sidebar', 'open the project from its card on the pick page',
      'switch to the Ask tab in the tab row', 'open Insights from the sidebar again'],
    backendChecks: ['the project row exists in PG tracer_project under the actor org'],
    browserChecks: [
      'the sidebar\'s Insights links to /dashboard/insights and, with no project remembered, opens /dashboard/insights/topics with the "pick a project" page and the tab row Topics, Ask, Reports',
      'the project\'s card opens /dashboard/insights/:id/topics with the Insights upgrade page and the tab row Topics, Ask, Reports',
      'the tab row\'s Ask opens /dashboard/insights/:id/ask with the Instant eval upgrade page',
      'the sidebar\'s Insights, with the project remembered, reopens it on its Topics tab, not on the Ask tab it was left on',
      'the browser never requests an Insights endpoint, since the gate denies Insights',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in 2 × UI_READY 120 s (signInThroughPage's goto, then its own 60 s waitForURL); four
  // UI_READY click stages 240 s (sidebar to the pick page, card to Topics, Ask tab, sidebar back to
  // Topics); API seed, PG read and headroom 60 s.
  test.setTimeout(420_000);
  page.setDefaultTimeout(UI_READY);
  const insightsRequests = recordRequests(page, INSIGHTS_API);

  const project = await test.step('seed: an Observe project in the actor org', () =>
    seedProject(actor, probe, testInfo, 'topics'));
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    projectId: project.id, projectName: project.name, organizationId: actor.organizationId,
    actorEmail: actor.email }) });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands (config-global.js PATH_AFTER_LOGIN, under /dashboard/), sidebar and all.
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  // Scoped to the nav landmarks, so a link in page content that starts with "Insights" cannot match.
  const navItem = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });

  await test.step('UI: the sidebar\'s Insights opens the Topics pick page, Topics first', async () => {
    await ui(navItem).toHaveAttribute('href', HUB);
    await navItem.click();
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
    // The URL is the claim here: a new browser context remembers no project (hubContext.js), and
    // with Topics on the landing opens the Topics pick page, not the Reports one
    // (InsightsHubLanding.jsx).
    await ui(page).toHaveURL(new RegExp(`${HUB}/topics$`));
    await expectTabs(page, ['Topics', 'Ask', 'Reports']);
  });

  await test.step('UI: the project\'s card opens its Topics tab behind the Insights gate', async () => {
    await page.getByRole('list', { name: PROJECTS, exact: true })
      .getByRole('link', { name: project.name, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${project.id}/topics$`));
    await ui(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toBeVisible();
    await expectTabs(page, ['Topics', 'Ask', 'Reports']);
    await testInfo.attach('topics-tab', { body: await page.screenshot(), contentType: 'image/png' });
  });

  await test.step('UI: the tab row\'s Ask opens Ask behind the Instant eval gate', async () => {
    await page.getByRole('navigation', { name: TAB_ROW })
      .getByRole('button', { name: ASK_TAB, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${project.id}/ask$`));
    await ui(page.getByRole('heading', { name: INSTANT_EVAL_TITLE, exact: true })).toBeVisible();
  });

  await test.step('UI: the sidebar\'s Insights reopens the project on Topics', async () => {
    // InsightsHubLanding.jsx opens the remembered project with no tab, the only in-app link that
    // names none, and InsightsHubPage.jsx sends it on to the default tab, Topics.
    await navItem.click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${project.id}/topics$`));
    await ui(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toBeVisible();
  });

  await test.step('browser check: nothing read Insights reports', async () => {
    expect(insightsRequests).toEqual([]);
  });
});
