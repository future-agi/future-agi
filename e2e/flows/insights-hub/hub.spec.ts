import type { Page, Response, TestInfo } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The E2E frontend is built with VITE_INSIGHTS_HUB=on (e2e-ci.yml, docker-bake.hcl),
// so the hub exists. The isolated stack has no Enterprise licence: Instant eval and
// Insights are denied with LICENSE_MISSING (OBS-E2E-053, OBS-E2E-058), so each hub
// tab shows the same upgrade page its Observe route shows. That is what proves the
// hub mounts the existing pages in their existing capability gates. Nothing is stubbed.

// frontend/src/routes/paths.js insightsHub and routes/sections/dashboard.jsx.
const HUB = '/dashboard/insights';
// tracer/urls.py; ProjectSerializer requires model_type (OBS-E2E-053 seeds the same body).
const PROJECTS = '/tracer/project/';
// InsightsHubPage.jsx's useGetProjectDetails: endpoints.project.projectExperimentDetail
// (tracer/views/project.py:ProjectViewSet.retrieve), as ObservePage reads it.
const projectRead = (id: string) => `/tracer/project/${id}/`;
// src/hooks/useCapabilities.js reads this; CapabilityGate and the tab marks decide from it.
const CAPABILITIES = '/api/capabilities/';
// Every Instant eval and Insights endpoint lives under one of these (tracer/urls.py).
const INSTANT_EVAL_API = '/tracer/instant-eval/';
const INSIGHTS_API = '/tracer/insights/';
const DENIED = 'LICENSE_MISSING';
// oss-upgrade-gate/constants.js titles, as OBS-E2E-053 and OBS-E2E-058 read them.
const INSTANT_EVAL_TITLE = 'Upgrade to use Instant eval';
const INSIGHTS_TITLE = 'Upgrade to use Insights';
// The hub's Topics routes gate on Insights but show the Topics card
// (routes/sections/dashboard.jsx, CapabilityGate preview="topics").
const TOPICS_TITLE = 'Upgrade to use Topics';
// HubFrame.jsx: the tab row, the picker and the tab names. FixedTab names a denied
// tab "<label>, Enterprise feature".
const TAB_ROW = 'Insights tabs';
const PICKER = 'Project';
const TOPICS_TAB = 'Topics, Enterprise feature';
const ASK_TAB = 'Ask, Enterprise feature';
const REPORTS_TAB = 'Insights, Enterprise feature';
// layouts/dashboard/config-navigation.jsx: the OBSERVE nav item, marked with
// capability-gate/EnterpriseMark.jsx ("Enterprise") when both hub features are denied.
const NAV_ITEM = /^Insights/;
const ENTERPRISE = 'Enterprise';
// components/observe-tabs/ObserveTabBar.jsx: the project tab bar's link-out. With the
// hub on, the bar has no Insights tab of its own (FixedTab would name a denied one
// "<label>, Enterprise feature"). The link-out opens Topics with the same entitlement
// as the hub's own Insights tab.
const LINK_OUT = 'Open in Insights hub, Enterprise feature';
const OBSERVE_INSIGHTS_TAB = 'Insights, Enterprise feature';
// PickProject.jsx and ResourceUnavailable.jsx (resourceLabel "project").
const PICK_TITLE = 'Pick a project';
const PROJECT_GONE = "This project doesn't exist or you don't have access";
// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

interface Capabilities { features: Record<string, { allowed: boolean; reason_code: string | null }> }
interface CreatedProject { result: { project_id: string; name: string } }
interface Seeded { id: string; name: string }

/** An Observe project of the actor's own, created the way the UI's API does. */
async function seedProject(actor: TestActor, probe: StateProbe, testInfo: TestInfo,
  label: string): Promise<Seeded> {
  const name = `e2e-${label}-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await actor.api.post<CreatedProject>(PROJECTS,
    { name, trace_type: 'observe', model_type: 'GenerativeLLM' });
  const id = created.result.project_id;
  const rows = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [name, actor.organizationId]);
  expect(rows).toEqual([{ id }]);
  return { id, name };
}

/** The method and path of every browser request under `prefix`. */
function recordRequests(page: Page, prefix: string): string[] {
  const seen: string[] = [];
  page.on('request', request => {
    const { pathname } = new URL(request.url());
    if (pathname.startsWith(prefix)) seen.push(`${request.method()} ${pathname}`);
  });
  return seen;
}

/** The browser's own GET of one API path, never an independent request. */
function browserRead(page: Page, path: string): Promise<Response> {
  return page.waitForResponse((r: Response) => {
    const url = new URL(r.url());
    return url.origin === new URL(E2E.apiUrl).origin && url.pathname === path
      && r.request().method() === 'GET';
  }, { timeout: UI_READY });
}

async function pickProject(page: Page, name: string): Promise<void> {
  await page.getByRole('combobox', { name: PICKER }).click();
  await page.getByRole('option', { name, exact: true }).click();
}

/** Opens the hub from the left nav, as a user does, from any dashboard page. */
async function openHubFromNav(page: Page): Promise<void> {
  // Scoped to the nav landmarks, so a link in page content that starts with
  // "Insights" cannot match.
  const item = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });
  await ui(item).toHaveAttribute('href', HUB);
  await ui(item.getByText(ENTERPRISE, { exact: true })).toBeVisible();
  await item.click();
}

async function expectUpgradePage(page: Page, title: string): Promise<void> {
  await ui(page.getByRole('heading', { name: title, exact: true })).toBeVisible();
}

test('INSIGHTSHUB-E2E-001: open the Insights hub from the nav and from a project, pick a project, switch tabs and projects', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-001', area: 'insights-hub',
    userGoal: 'Open the Insights hub from the left nav or from a project\'s tab bar, pick a project, move between its Topics, Ask and Insights tabs and to another project, and come back to the last project; a link to a missing project shows a not-found page instead of a tab',
    steps: ['create two Observe projects through the API', 'open the Insights hub from the left nav',
      'pick the first project', 'switch to the Ask tab', 'pick the second project in the picker',
      'open the Insights hub from the left nav again',
      'open the first project in Observe and follow its Insights link-out',
      'open a hub link to a project that does not exist'],
    backendChecks: [
      'both project rows exist in PG tracer_project under the actor org',
      'the capabilities API denies instant_eval and insights with LICENSE_MISSING',
      'the hub reads each project it opens through the project detail API (200), and a missing project through the same API (404 or the legacy 400)',
    ],
    browserChecks: [
      'the OBSERVE nav item Insights links to /dashboard/insights and carries the Enterprise mark, since both hub features are denied',
      'with no remembered project the hub opens the Topics "pick a project" page',
      'picking a project opens /dashboard/insights/:id/topics with the Topics upgrade page, the Insights tab shows the Insights one, and all three tabs carry the Enterprise mark',
      'the Ask tab opens /dashboard/insights/:id/ask with the Instant eval upgrade page',
      'the picker keeps the Ask tab when it opens the second project',
      'opening the hub from the nav again lands on the second project',
      'the project tab bar has no Insights tab of its own; its "Open in Insights hub" link-out, marked Enterprise, opens /dashboard/insights/:id/topics',
      'a link to a missing project shows the not-found page and no upgrade page',
      'the browser never requests an Instant eval or Insights endpoint',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(360_000); // Seven UI_READY browser stages share 300 s; API/PG and headroom 60 s.
  page.setDefaultTimeout(UI_READY);
  const instantEvalRequests = recordRequests(page, INSTANT_EVAL_API);
  const insightsRequests = recordRequests(page, INSIGHTS_API);

  const [first, second] = await test.step('seed: two Observe projects in the actor org', async () => [
    await seedProject(actor, probe, testInfo, 'hub-a'),
    await seedProject(actor, probe, testInfo, 'hub-b'),
  ]);
  await testInfo.attach('projects', { contentType: 'application/json',
    body: JSON.stringify({ first, second, organizationId: actor.organizationId }) });

  await test.step('backend check: the stack denies Instant eval and Insights for a missing licence', async () => {
    const caps = await actor.api.get<Capabilities>(CAPABILITIES);
    expect(caps.features.instant_eval).toMatchObject({ allowed: false, reason_code: DENIED });
    expect(caps.features.insights).toMatchObject({ allowed: false, reason_code: DENIED });
  });

  await test.step('UI: the nav item, with no remembered project, opens the Topics pick page', async () => {
    await page.goto('/dashboard/observe', { waitUntil: 'domcontentloaded' });
    await openHubFromNav(page);
    await ui(page).toHaveURL(new RegExp(`${HUB}/topics$`));
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
  });

  await test.step('UI + API: picking a project opens its Topics tab', async () => {
    const read = browserRead(page, projectRead(first.id));
    await pickProject(page, first.name);
    expect((await read).status()).toBe(200);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/topics$`));
    await expectUpgradePage(page, TOPICS_TITLE);
    const tabs = page.getByRole('navigation', { name: TAB_ROW });
    await ui(tabs.getByRole('button', { name: TOPICS_TAB, exact: true })).toHaveAttribute('aria-pressed', 'true');
    await ui(tabs.getByRole('button', { name: ASK_TAB, exact: true })).toBeVisible();
    await ui(tabs.getByRole('button', { name: REPORTS_TAB, exact: true })).toBeVisible();
    await tabs.getByRole('button', { name: REPORTS_TAB, exact: true }).click();
    await ui(page).toHaveURL(url => url.pathname === `${HUB}/${first.id}/reports`);
    await expectUpgradePage(page, INSIGHTS_TITLE);
    await testInfo.attach('reports-tab', { body: await page.screenshot(), contentType: 'image/png' });
  });

  await test.step('UI: the Ask tab opens Ask for the same project', async () => {
    await page.getByRole('navigation', { name: TAB_ROW })
      .getByRole('button', { name: ASK_TAB, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/ask$`));
    await expectUpgradePage(page, INSTANT_EVAL_TITLE);
  });

  await test.step('UI + API: the picker opens the second project on the same tab', async () => {
    const read = browserRead(page, projectRead(second.id));
    await pickProject(page, second.name);
    expect((await read).status()).toBe(200);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${second.id}/ask$`));
    await expectUpgradePage(page, INSTANT_EVAL_TITLE);
  });

  await test.step('UI: the nav item again lands on the last project', async () => {
    await openHubFromNav(page);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${second.id}/topics$`));
    await expectUpgradePage(page, TOPICS_TITLE);
  });

  await test.step('UI: a project\'s Insights link-out, its tab bar\'s only Insights entry, opens it in the hub', async () => {
    await page.goto(`/dashboard/observe/${first.id}/llm-tracing?tab=traces&selectedTab=trace`,
      { waitUntil: 'domcontentloaded' });
    const linkOut = page.getByRole('link', { name: LINK_OUT, exact: true });
    await ui(linkOut).toHaveAttribute('href', `${HUB}/${first.id}/topics`);
    // Read once the bar has rendered (the link-out is in it).
    await expect(page.getByRole('button', { name: OBSERVE_INSIGHTS_TAB, exact: true })).toHaveCount(0);
    await linkOut.click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/topics$`));
    await expectUpgradePage(page, TOPICS_TITLE);
  });

  await test.step('UI + API: a link to a missing project shows the not-found page, not a tab', async () => {
    const missing = randomUUID();
    const read = browserRead(page, projectRead(missing));
    await page.goto(`${HUB}/${missing}/reports`, { waitUntil: 'domcontentloaded' });
    const response = await read;
    expect([400, 404]).toContain(response.status());
    await ui(page.getByText(PROJECT_GONE, { exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: TOPICS_TITLE, exact: true })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: INSTANT_EVAL_TITLE, exact: true })).toHaveCount(0);
  });

  await test.step('browser check: the hub never called Instant eval or Insights', async () => {
    expect(instantEvalRequests).toEqual([]);
    expect(insightsRequests).toEqual([]);
  });
});
