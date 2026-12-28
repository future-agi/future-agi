import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { HUB, recordRequests, seedProject, insightsNav, insightsTabs, topicsPath } from './hub-seed';

// The ordinary actor has an Observe project but lacks the Insights entitlement.
// A project is accessible even if its reports are unavailable to this organization.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

test('INSIGHTSHUB-E2E-003: Insights opens Topics first and protects unlicensed reports', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-003', area: 'insights-hub',
    userGoal: 'Pick a project from Insights and see the license requirement for Topics.',
    steps: [
      'Create an Observe project in the customer organization.',
      'Sign in through the sign-in page.',
      'Open the Insights sidebar link marked Enterprise and pick the project card.',
    ],
    backendChecks: [
      'The seeded project exists in the actor organization in tracer_project.',
      'The browser reads /api/capabilities/ and Insights is denied with LICENSE_MISSING.',
    ],
    browserChecks: [
      'The picker opens at /dashboard/insights/topics and the selected project shows Upgrade to use Topics.',
      'The Topics, Ask and Insights tabs remain visible and marked Enterprise.',
      'No requests fetch reports, Topics data or change explanations.',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(240_000);
  page.setDefaultTimeout(UI_READY);
  const project = await test.step('Create an accessible Observe project', () =>
    seedProject(actor, probe, testInfo, 'topics'));

  await test.step('Sign in and verify the denied capability', async () => {
    const [response] = await Promise.all([
      page.waitForResponse(r => {
        const url = new URL(r.url());
        return url.origin === new URL(E2E.apiUrl).origin && url.pathname === '/api/capabilities/'
          && r.request().method() === 'GET' && r.status() === 200;
      }, { timeout: 2 * UI_READY }),
      signInThroughPage(page, actor),
    ]);
    expect((await response.json()).features.insights).toMatchObject({
      allowed: false, reason_code: 'LICENSE_MISSING',
    });
  }, { timeout: 2 * UI_READY });

  await test.step('Select a project and confirm Topics checks access before reading protected data', async () => {
    const item = insightsNav(page);
    await ui(item).toHaveAttribute('href', HUB);
    await ui(item.getByText('Enterprise', { exact: true })).toBeVisible();
    const reads = ['/tracer/insights/', '/tracer/topics/', '/tracer/why/']
      .map(prefix => recordRequests(page, prefix));
    await item.click();
    await ui(page).toHaveURL(url => url.pathname === `${HUB}/topics`);
    await page.getByRole('list', { name: 'Projects', exact: true })
      .getByRole('link', { name: project.name, exact: true }).click();
    // The Topics routes gate on Insights and show the Topics card
    // (routes/sections/dashboard.jsx, CapabilityGate preview="topics").
    await ui(page.getByRole('heading', { name: 'Upgrade to use Topics', exact: true })).toBeVisible();
    await ui(page).toHaveURL(url => url.pathname === topicsPath(project.id));
    const buttons = insightsTabs(page).getByRole('button', { name: /^(Topics|Ask|Insights), Enterprise feature$/ });
    await ui(buttons).toHaveCount(3);
    for (const [index, label] of ['Topics', 'Ask', 'Insights'].entries()) {
      await ui(buttons.nth(index)).toHaveAccessibleName(`${label}, Enterprise feature`);
    }
    await ui(buttons.first()).toHaveAttribute('aria-pressed', 'true');
    expect(reads.flat()).toEqual([]);
    await testInfo.attach('topics-gate', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: UI_READY });
});
