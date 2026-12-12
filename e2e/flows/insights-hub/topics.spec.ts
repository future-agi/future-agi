import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { TOPICS, recordRequests, seedProject, topicsNav } from './hub-seed';

// The ordinary actor has an Observe project but lacks the Insights entitlement.
// The Topics gate must resolve before the landing page can restore a project.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

test('INSIGHTSHUB-E2E-003: standalone Topics checks access before showing a project', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-003', area: 'insights-hub',
    userGoal: 'Open Topics from Observe and see the license requirement before selecting a project.',
    steps: [
      'Create an Observe project in the customer organization.',
      'Sign in through the sign-in page.',
      'Open the Topics sidebar link marked Enterprise.',
    ],
    backendChecks: [
      'The seeded project exists in the actor organization in tracer_project.',
      'The browser reads /api/capabilities/ and Insights is denied with LICENSE_MISSING.',
    ],
    browserChecks: [
      'Topics links to /dashboard/topics and displays Upgrade to use Insights at that URL.',
      'The project picker and Topics navigation stay hidden.',
      'No requests fetch the project detail, reports, Topics data or change explanations.',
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

  await test.step('Open Topics and confirm access is checked before project selection', async () => {
    const item = topicsNav(page);
    await ui(item).toHaveAttribute('href', TOPICS);
    await ui(item.getByText('Enterprise', { exact: true })).toBeVisible();
    const reads = ['/tracer/insights/', '/tracer/topics/', '/tracer/why/', `/tracer/project/${project.id}/`]
      .map(prefix => recordRequests(page, prefix));
    await item.click();
    await ui(page.getByRole('heading', { name: 'Upgrade to use Insights', exact: true })).toBeVisible();
    await ui(page).toHaveURL(url => url.pathname === TOPICS);
    await expect(page.getByRole('combobox', { name: 'Project', exact: true })).toHaveCount(0);
    await expect(page.getByRole('navigation', { name: 'Topics views' })).toHaveCount(0);
    expect(reads.flat()).toEqual([]);
    await testInfo.attach('topics-gate', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: UI_READY });
});
