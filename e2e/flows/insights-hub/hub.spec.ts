import type { Locator, Page, Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { recordRequests, seedProject, type Seeded } from './hub-seed';

// This flow needs a frontend running with VITE_INSIGHTS_HUB=on and VITE_TOPICS_TAB=on, so the
// hub exists with its Topics tab and a project opens on Topics. The ordinary legs pass both at
// container start (e2e-ci.yml job env -> docker-compose.e2e.yml and
// docker-compose.standalone-e2e.yml -> frontend/docker-entrypoint.sh writing /config.js); local
// bin/e2e builds also bake them in. Without VITE_TOPICS_TAB, topicsTabFlag.js falls back to
// PostHog (off here): no ⓘ, no Topics default tab, no T shortcut, and every /topics stage below
// fails.
// The isolated stack has no Enterprise licence: Instant eval and Insights are denied with
// LICENSE_MISSING (OBS-E2E-053, OBS-E2E-058), so each hub tab shows the same upgrade page its
// Observe route shows (Topics reads Insights, so it shows the Insights one). That is what proves
// the hub mounts the existing pages in their existing capability gates. Nothing is stubbed.
// Each test's browser starts signed out (lib/page-sign-in.ts): the actor, an e2e-p<n>- customer
// without the licence, signs in once through the sign-in page and reaches every page by clicks:
// the sidebar, a project card, the tab row, a project's row in Tracing and its tab bar.

// frontend/src/routes/paths.js insightsHub and routes/sections/dashboard.jsx.
const HUB = '/dashboard/insights';
// InsightsHubPage.jsx's useGetProjectDetails: endpoints.project.projectExperimentDetail
// (tracer/views/project.py:ProjectViewSet.retrieve), as ObservePage reads it.
const projectRead = (id: string) => `/tracer/project/${id}/`;
// project-detail/DeleteProject.jsx sends DELETE here with project_ids (utils/axios.js
// deleteObservePrototype; tracer/views/project.py ProjectView.delete, a soft delete).
const PROJECTS = '/tracer/project/';
// src/hooks/useCapabilities.js reads this; CapabilityGate and the tab marks decide from it.
const CAPABILITIES = '/api/capabilities/';
// Every Instant eval and Insights endpoint lives under one of these (tracer/urls.py).
const INSTANT_EVAL_API = '/tracer/instant-eval/';
const INSIGHTS_API = '/tracer/insights/';
const DENIED = 'LICENSE_MISSING';
// oss-upgrade-gate/constants.js titles, as OBS-E2E-053 and OBS-E2E-058 read them.
const INSTANT_EVAL_TITLE = 'Upgrade to use Instant eval';
const INSIGHTS_TITLE = 'Upgrade to use Insights';
// HubFrame.jsx: the tab row, the picker and the tab names. FixedTab names a denied
// tab "<label>, Enterprise feature".
const TAB_ROW = 'Insights tabs';
const PICKER = 'Project';
// HubFrame.jsx ProjectPicker: the toast after a switch reads "Showing <project name>".
const SWITCHED = 'Showing';
const TOPICS_TAB = 'Topics, Enterprise feature';
const ASK_TAB = 'Ask, Enterprise feature';
const REPORTS_TAB = 'Reports, Enterprise feature';
// layouts/dashboard/config-navigation.jsx: the OBSERVE nav item, marked with
// capability-gate/EnterpriseMark.jsx ("Enterprise") when both hub features are denied.
const NAV_ITEM = /^Insights/;
const ENTERPRISE = 'Enterprise';
// layouts/dashboard/config-navigation.jsx: the OBSERVE section's Tracing item (paths.dashboard.observe),
// a link in the sidebar's nav landmark (nav-section-vertical.jsx); the hub's tab row holds buttons only.
const TRACING = 'Tracing';
// routes/paths.js dashboard.observe: the project list (ProjectWrapperView.jsx, ObserveListView.jsx);
// a row click opens <OBSERVE>/<id>/llm-tracing (ObserveListView.jsx onRowClick).
const OBSERVE = '/dashboard/observe';
// sections/projects/ObserveHeader.jsx: the project header's Settings icon button, named by its
// CustomTooltip title (an MUI Tooltip names its child by a string title, as FixedTab.jsx notes),
// opens project-detail/ConfigureProject.jsx. Its Delete, aria-label "delete-project", is enabled for
// an organization Owner (project/useObserveProjectPermissions.js, utils/rolePermissionMapping.js
// DELETE_PROJECT) and opens project-detail/DeleteProject.jsx: a dialog with no accessible name,
// found by its title text, whose Delete button carries aria-label "update-project" (as Configure's
// Update does, so it is matched inside the dialog). Success toasts "<project name> has been deleted"
// and opens the project list (ConfigureProject.jsx handleDeleteSuccess).
const SETTINGS = 'Settings';
const DELETE_PROJECT = 'delete-project';
const DELETE_DIALOG = 'Delete Project';
const CONFIRM_DELETE = 'update-project';
const deletedToast = (projectName: string) => `${projectName} has been deleted`;
// components/observe-tabs/ObserveTabBar.jsx: the project tab bar's link-out, and the
// Observe Insights tab it sits beside (FixedTab names a denied tab "<label>, Enterprise feature").
// The link-out opens Topics, which needs Insights and is denied here, so it carries the
// same mark in its name.
const LINK_OUT = 'Open in Insights hub, Enterprise feature';
const OBSERVE_INSIGHTS_TAB = 'Insights, Enterprise feature';
// ObserveTabBar.jsx:202-206 (hubLinkHint) and :485-489 (the link-out's CustomTooltip title):
// with Topics on, the tooltip names the project (ObservePage.jsx:354, projectDetail?.name) and
// its hub tabs (listHubTabs :162-167 over hubTabsFor, insightsHubLinks.js:22-25), with
// " · Press T" since topicsShortcut is true (:200-201). The link opens Topics, which needs
// Insights, denied here (:194-196), so the "Enterprise feature · " prefix applies. The "·" is
// U+00B7. ObserveTabBar.test.jsx:499-501 pins the same text.
const linkOutTooltip = (projectName: string) =>
  `Enterprise feature · Opens Insights for ${projectName}: Topics, Ask and Reports · Press T`;
// HubFrame.jsx HubFit: with Topics on, the ⓘ beside the title is an IconButton named
// "How they fit together" (:240-250, aria-haspopup="dialog", aria-expanded); it opens a
// CustomPopover whose paper is role="dialog", aria-modal, labelled by its h2 of the same text
// (:258-265, :268-275). While it is open the page behind it is aria-hidden
// (InsightsHubPage.test.jsx:484-486), so the ⓘ is then found with includeHidden.
const FIT = 'How they fit together';
// HubFrame.jsx FitTab: each link is named "<label>, <question>" (:154-156; questions :65-69),
// with ", Enterprise feature" appended when the tab's feature is denied (:154-156, locked from
// :296 via TAB_META :41-57). This stack denies Instant eval (Ask) and Insights (Topics, Reports),
// so all three carry it (InsightsHubPage.test.jsx:587-589 pins that form).
const FIT_TOPICS = "Topics, What's happening?, Enterprise feature";
const FIT_ASK = 'Ask, Is this happening?, Enterprise feature';
const FIT_REPORTS = 'Reports, Why is it happening?, Enterprise feature';
// HubFrame.jsx: the <ul aria-label="Hand-offs"> (:303-305), one <li> per HAND_OFFS entry
// (:71-74), "<from>" + arrow svg + visually hidden " to " + "<to>" + visually hidden ": " +
// "<label>" (:321-358). Iconify renders only an svg, no text (iconify.jsx:50-58).
const HAND_OFFS_LIST = 'Hand-offs';
const HAND_OFFS = ['Topics to Ask: Check one thing', 'Topics to Reports: Explain a topic'];
// HubFirstVisitStrip.jsx: on a viewer's first visit, a role="note" of this name sits between
// the header and the tab row, holding the popover's three links (no hand-offs) and a Hide
// button. PickProject.jsx asks for it once the projects load, its links disabled (FitTab:
// role="link", aria-disabled, no href) until a project is picked; any navigation retires it.
// Each browser context starts with nothing recorded of this actor's visit.
const STRIP = 'How Topics, Ask and Reports fit together';
const HIDE = 'Hide';
// HubFrame.jsx HubFitColumns: the strip's links stack one per row below MUI's sm breakpoint
// (600px), its arrows hidden. NARROW is a small phone's width.
const NARROW = { width: 320, height: 720 };
const DESKTOP = { width: 1280, height: 720 };
// HubFrame.jsx FitTab: in the strip (compact) each link holds its question (TAB_QUESTION) and then
// its label, two text spans that are flex items of a wrapping row.
const STRIP_TABS = [
  { tab: 'Topics', question: "What's happening?" },
  { tab: 'Ask', question: 'Is this happening?' },
  { tab: 'Reports', question: 'Why is it happening?' },
];
// PickProject.jsx and ResourceUnavailable.jsx (resourceLabel "project").
const PICK_TITLE = 'Pick a project';
const PROJECT_GONE = "This project doesn't exist or you don't have access";
// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

interface Capabilities { features: Record<string, { allowed: boolean; reason_code: string | null }> }

/** The browser's own GET of one API path, never an independent request. */
function browserRead(page: Page, path: string): Promise<Response> {
  return page.waitForResponse((r: Response) => {
    const url = new URL(r.url());
    return url.origin === new URL(E2E.apiUrl).origin && url.pathname === path
      && r.request().method() === 'GET';
  }, { timeout: UI_READY });
}

// HubFrame.jsx ProjectPicker is a searchable Autocomplete: typing part of the name narrows
// the list (the actor org may hold other projects), then the exact option is picked.
async function pickProject(page: Page, name: string): Promise<void> {
  await page.getByRole('combobox', { name: PICKER }).fill(name);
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

/** Opens a project in Observe as a user does: Tracing in the sidebar, then the project's row. */
async function openInObserve(page: Page, project: Seeded): Promise<void> {
  await page.getByRole('navigation').getByRole('link', { name: TRACING, exact: true }).click();
  await ui(page).toHaveURL(new RegExp(`${OBSERVE}/?$`));
  // components/data-table/DataTable.jsx (MUI DataGrid) with ObserveListView.jsx's name cell; the
  // name appears elsewhere in the row only as an aria-label (TagPicker.jsx), so the text is single.
  await page.getByRole('grid').getByText(project.name, { exact: true }).click();
  await ui(page).toHaveURL(new RegExp(`${OBSERVE}/${project.id}/llm-tracing(\\?|$)`));
}

/** The layout box of an element the page has laid out, read from the page. */
async function boxOf(locator: Locator, what: string): Promise<{ x: number; y: number; width: number; height: number }> {
  const box = await locator.boundingBox();
  if (!box) throw new Error(`${what} has no layout box`);
  return box;
}

/**
 * At NARROW, the strip's three links stack, one per row, each with its question and label text
 * inside its own box, and Hide is wholly in view. The same for the pick page's disabled links and a
 * project page's live ones. Each text span is a flex item that cannot shrink below its longest
 * word (HubFrame.jsx FitTab), so its box holds its text, and a span outside its link's box is text
 * spilling out of the link.
 */
async function expectStripStacksNarrow(page: Page): Promise<void> {
  expect(page.viewportSize()).toEqual(NARROW);
  const strip = page.getByRole('note', { name: STRIP, exact: true });
  await ui(strip).toBeVisible();
  const links = strip.getByRole('link');
  await ui(links).toHaveCount(STRIP_TABS.length);
  let previousBottom = Number.NEGATIVE_INFINITY;
  for (const [i, { tab, question }] of STRIP_TABS.entries()) {
    const link = links.nth(i);
    await ui(link).toHaveAccessibleName(new RegExp(`^${tab}, `));
    const row = await boxOf(link, tab);
    // 1px for subpixel layout; links side by side would overlap by a full row.
    expect(row.y, `${tab} starts on its own row`).toBeGreaterThanOrEqual(previousBottom - 1);
    // The compact Enterprise mark after the label is an icon with no text (EnterpriseMark.jsx), so
    // the label span's text is the label alone.
    for (const text of [question, tab]) {
      const textEl = link.getByText(text, { exact: true });
      // A clipped span could keep its box inside the link while hiding text, so the span must
      // also let its text show (HubFrame.jsx FitTab sets no overflow on it).
      await ui(textEl, `${tab}'s "${text}" is not clipped`).toHaveCSS('overflow', 'visible');
      const span = await boxOf(textEl, `${tab}'s "${text}"`);
      expect(span.x, `${tab}'s "${text}" starts inside it`).toBeGreaterThanOrEqual(row.x - 1);
      expect(span.x + span.width, `${tab}'s "${text}" ends inside it`).toBeLessThanOrEqual(row.x + row.width + 1);
      expect(span.y, `${tab}'s "${text}" starts inside it`).toBeGreaterThanOrEqual(row.y - 1);
      expect(span.y + span.height, `${tab}'s "${text}" ends inside it`).toBeLessThanOrEqual(row.y + row.height + 1);
    }
    previousBottom = row.y + row.height;
  }
  await ui(strip.getByRole('button', { name: HIDE, exact: true })).toBeInViewport({ ratio: 1 });
}

async function expectUpgradePage(page: Page, title: string): Promise<void> {
  await ui(page.getByRole('heading', { name: title, exact: true })).toBeVisible();
}

test('INSIGHTSHUB-E2E-001: open the Insights hub from the nav and from a project, pick a project, switch tabs and projects', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-001', area: 'insights-hub',
    userGoal: 'Sign in, open the Insights hub from the left nav or from a project\'s tab bar in Tracing (link-out, or the T key), pick a project, use \'How they fit together\' to see how its Topics, Ask and Reports tabs and their hand-offs relate and jump to one, move between tabs and to another project, and come back to the last project; a project deleted from its settings in Tracing shows a not-found page in the hub after a reload, instead of a tab',
    steps: ['create two Observe projects through the API', 'sign in through the sign-in page',
      'open the Insights hub from the left nav',
      'read the pick page\'s first-visit strip, then narrow the window to 320 CSS pixels and back',
      'open the first project from its card',
      'open "How they fit together" from the ⓘ beside the title, then follow its Reports link',
      'switch to the Ask tab in the tab row', 'type the second project\'s name in the picker and pick it',
      'open the Insights hub from the left nav again',
      'open Tracing from the left nav and the first project\'s row, hover its Insights link-out to read the tooltip, then follow the link',
      'open Tracing from the left nav and the first project\'s row, open its Settings, choose Delete, then Delete in "Delete Project"',
      'open the Insights hub from the left nav, which reopens the first project, and reload the page',
      'open Tracing from the left nav and the second project\'s row, then press T'],
    backendChecks: [
      'both project rows exist in PG tracer_project under the actor org',
      'the capabilities API denies instant_eval and insights with LICENSE_MISSING',
      'the hub reads each project it opens through the project detail API (200), and the deleted first project through the same API (404 or the legacy 400)',
      'Delete in the project\'s settings sends DELETE /tracer/project/ (200), and PG tracer_project then marks the first project deleted and not the second',
    ],
    browserChecks: [
      'the OBSERVE nav item Insights links to /dashboard/insights and carries the Enterprise mark, since both hub features are denied',
      'the loaded picker shows the first-visit strip with three disabled links; opening a project from its card retires it',
      'clicking a project\'s card opens /dashboard/insights/:id/topics with the Insights upgrade page, and the Topics, Ask and Reports tabs all carry the Enterprise mark',
      'at 320 CSS pixels the pick page\'s strip stacks its three links one per row with each link\'s text inside it, and its Hide button is wholly in view',
      'on the Topics tab, the ⓘ "How they fit together" opens a dialog of that name whose links are exactly "Topics, What\'s happening?, Enterprise feature" → /dashboard/insights/:id/topics (aria-current="page"), "Ask, Is this happening?, Enterprise feature" → /dashboard/insights/:id/ask and "Reports, Why is it happening?, Enterprise feature" → /dashboard/insights/:id/reports',
      'the dialog\'s Hand-offs list reads exactly "Topics to Ask: Check one thing", "Topics to Reports: Explain a topic"',
      'its Reports link closes the dialog and opens /dashboard/insights/:id/reports with the Insights upgrade page; the first-visit strip is gone and the ⓘ stays',
      'the Ask tab, from Reports, opens /dashboard/insights/:id/ask with the Instant eval upgrade page',
      'the picker shows the open project, picks one by typed name, keeps the Ask tab when it opens the second project, and toasts "Showing <name>"',
      'opening the hub from the nav again lands on the second project\'s Topics tab, with no first-visit strip',
      'the first project\'s row in Tracing opens /dashboard/observe/:id/llm-tracing, whose tab bar keeps its Insights tab, and its "Open in Insights hub" link-out, marked Enterprise like that tab, opens /dashboard/insights/:id/topics',
      'the link-out\'s tooltip reads "Enterprise feature · Opens Insights for <project name>: Topics, Ask and Reports · Press T"',
      'in Tracing, the first project\'s Settings opens its configuration, whose Delete is enabled for the organization Owner and opens "Delete Project"; its Delete toasts "<project name> has been deleted" and opens the project list at /dashboard/observe',
      'the nav item then reopens the deleted first project, and on reload the hub shows the not-found page and neither upgrade page',
      'on another project\'s Observe page, opened from its row in Tracing, pressing T opens /dashboard/insights/<that id>/topics with the Insights upgrade page',
      'the browser never requests an Instant eval or Insights endpoint',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in 2 × UI_READY 120 s (signInThroughPage's goto, then its own wait). Twenty-two UI_READY
  // stages 1,320 s: the nav to the pick page, its strip at 320 CSS pixels, a card, the ⓘ popover,
  // its Reports link, the Ask tab, the picker, the nav again; Tracing, the first project's row,
  // the link-out's tooltip, the link-out; Tracing again, the row again, Settings, Delete, the
  // dialog's Delete; the nav to the deleted project, the reload; Tracing, the second project's row,
  // T. Seed, capabilities and PG reads and headroom 60 s. 120 + 1,320 + 60 = 1,500 s. No poll
  // budget: nothing waits on a collector, Temporal or CDC table.
  test.setTimeout(1_500_000);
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

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands (config-global.js PATH_AFTER_LOGIN, under /dashboard/), sidebar and all.
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the nav item, with no remembered project, opens the Topics pick page', async () => {
    await openHubFromNav(page);
    await ui(page).toHaveURL(new RegExp(`${HUB}/topics$`));
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
    // A first visit: the loaded picker shows the strip, its links waiting for a project.
    const strip = page.getByRole('note', { name: STRIP, exact: true });
    await ui(strip).toBeVisible();
    const stripLinks = strip.getByRole('link');
    await ui(stripLinks).toHaveCount(3);
    await ui(stripLinks.nth(0)).toHaveAccessibleName(FIT_TOPICS);
    await ui(stripLinks.nth(1)).toHaveAccessibleName(FIT_ASK);
    await ui(stripLinks.nth(2)).toHaveAccessibleName(FIT_REPORTS);
    for (const i of [0, 1, 2]) {
      await ui(stripLinks.nth(i)).toHaveAttribute('aria-disabled', 'true');
      await ui(stripLinks.nth(i)).not.toHaveAttribute('href');
    }
    await ui(strip.getByRole('button', { name: HIDE, exact: true })).toBeVisible();
    await testInfo.attach('pick-page-strip', { body: await page.screenshot(), contentType: 'image/png' });
    const desktop = page.viewportSize() ?? DESKTOP;
    await page.setViewportSize(NARROW);
    await expectStripStacksNarrow(page);
    await testInfo.attach('pick-page-strip-320', { body: await page.screenshot(), contentType: 'image/png' });
    // Back to desktop for the pick; the strip is still up until a project opens.
    await page.setViewportSize(desktop);
    await ui(page.getByRole('note', { name: STRIP, exact: true })).toBeVisible();
  });

  await test.step('UI + API: a project\'s card opens its Topics tab', async () => {
    const read = browserRead(page, projectRead(first.id));
    await page.getByRole('list', { name: 'Projects', exact: true })
      .getByRole('link', { name: first.name, exact: true }).click();
    expect((await read).status()).toBe(200);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/topics$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
    const tabs = page.getByRole('navigation', { name: TAB_ROW });
    await ui(tabs.getByRole('button', { name: TOPICS_TAB, exact: true })).toBeVisible();
    await ui(tabs.getByRole('button', { name: ASK_TAB, exact: true })).toBeVisible();
    await ui(tabs.getByRole('button', { name: REPORTS_TAB, exact: true })).toBeVisible();
    // Opening a project retired the strip the pick page showed.
    await expect(page.getByRole('note', { name: STRIP, exact: true })).toHaveCount(0);
    await testInfo.attach('topics-tab', { body: await page.screenshot(), contentType: 'image/png' });
  });

  await test.step('UI: "How they fit together" links the project\'s tabs and hand-offs; its Reports link opens Reports', async () => {
    const info = page.getByRole('button', { name: FIT, exact: true });
    await ui(info).toHaveAttribute('aria-expanded', 'false');
    await info.click();
    const dialog = page.getByRole('dialog', { name: FIT, exact: true });
    await ui(dialog).toBeVisible();
    // The page behind the open popover is aria-hidden, so the ⓘ needs includeHidden here.
    await ui(page.getByRole('button', { name: FIT, exact: true, includeHidden: true }))
      .toHaveAttribute('aria-expanded', 'true');
    // Exact set: three links, in tab order (HubFrame.jsx:277-300). The open tab's link is the
    // page as it stands (:186-188), here /topics with no query or hash (asserted above); the
    // others are hubPath(id, tab) (:188). Only the open tab carries aria-current="page" (:190).
    const links = dialog.getByRole('link');
    await ui(links).toHaveCount(3);
    await ui(links.nth(0)).toHaveAccessibleName(FIT_TOPICS);
    await ui(links.nth(0)).toHaveAttribute('href', `${HUB}/${first.id}/topics`);
    await ui(links.nth(0)).toHaveAttribute('aria-current', 'page');
    await ui(links.nth(1)).toHaveAccessibleName(FIT_ASK);
    await ui(links.nth(1)).toHaveAttribute('href', `${HUB}/${first.id}/ask`);
    await ui(links.nth(1)).not.toHaveAttribute('aria-current');
    await ui(links.nth(2)).toHaveAccessibleName(FIT_REPORTS);
    await ui(links.nth(2)).toHaveAttribute('href', `${HUB}/${first.id}/reports`);
    await ui(links.nth(2)).not.toHaveAttribute('aria-current');
    await ui(dialog.getByRole('list', { name: HAND_OFFS_LIST, exact: true }).getByRole('listitem'))
      .toHaveText(HAND_OFFS);
    await testInfo.attach('fit-popover', { body: await page.screenshot(), contentType: 'image/png' });
    // A plain click goes through the tab row's handler and closes the popover (:191-204, :233-236).
    await dialog.getByRole('link', { name: FIT_REPORTS, exact: true }).click();
    await ui(dialog).toBeHidden();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/reports$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
    // The strip stays retired; the ⓘ stays as the way back to it.
    await expect(page.getByRole('note', { name: STRIP, exact: true })).toHaveCount(0);
    await ui(info).toBeVisible();
  });

  await test.step('UI: the Ask tab opens Ask for the same project, from Reports', async () => {
    await page.getByRole('navigation', { name: TAB_ROW })
      .getByRole('button', { name: ASK_TAB, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/ask$`));
    await expectUpgradePage(page, INSTANT_EVAL_TITLE);
  });

  await test.step('UI + API: the searchable picker opens the second project on the same tab', async () => {
    // The picker shows the open project's name.
    await ui(page.getByRole('combobox', { name: PICKER })).toHaveValue(first.name);
    const read = browserRead(page, projectRead(second.id));
    await pickProject(page, second.name);
    // Read first: the toast hides itself after a few seconds.
    await ui(page.getByText(`${SWITCHED} ${second.name}`, { exact: true })).toBeVisible();
    expect((await read).status()).toBe(200);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${second.id}/ask$`));
    await expectUpgradePage(page, INSTANT_EVAL_TITLE);
  });

  await test.step('UI: the nav item again lands on the last project', async () => {
    await openHubFromNav(page);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${second.id}/topics$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
    // The first visit is over, so reopening the hub brings no strip back.
    await expect(page.getByRole('note', { name: STRIP, exact: true })).toHaveCount(0);
  });

  await test.step('UI: Tracing\'s row opens the first project in Observe; its Insights link-out names it in its tooltip and opens it in the hub; its Insights tab stays', async () => {
    await openInObserve(page, first);
    await ui(page.getByRole('button', { name: OBSERVE_INSIGHTS_TAB, exact: true })).toBeVisible();
    const linkOut = page.getByRole('link', { name: LINK_OUT, exact: true });
    await ui(linkOut).toHaveAttribute('href', `${HUB}/${first.id}/topics`);
    // MUI Tooltip (CustomTooltip.jsx:11) renders role="tooltip". The project name loads
    // asynchronously and reads "this project" until it arrives (ObserveTabBar.jsx:203), so the
    // exact text polls until the minted name is there.
    await linkOut.hover();
    await ui(page.getByRole('tooltip')).toHaveText(linkOutTooltip(first.name));
    await linkOut.click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}/topics$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
  });

  // The delete leg sits here, before the T step: the link-out above left the first project as the
  // one the hub remembers, which the nav item reopens below; the T step then opens the second.
  await test.step('UI + API: the first project\'s settings in Tracing delete it', async () => {
    await openInObserve(page, first);
    await page.getByRole('button', { name: SETTINGS, exact: true }).click();
    const remove = page.getByRole('button', { name: DELETE_PROJECT, exact: true });
    await ui(remove).toBeEnabled();
    await remove.click();
    const dialog = page.getByRole('dialog').filter({ has: page.getByText(DELETE_DIALOG, { exact: true }) });
    await ui(dialog).toBeVisible();
    const deleted = page.waitForResponse((r: Response) => {
      const url = new URL(r.url());
      return url.origin === new URL(E2E.apiUrl).origin && url.pathname === PROJECTS
        && r.request().method() === 'DELETE';
    }, { timeout: UI_READY });
    await dialog.getByRole('button', { name: CONFIRM_DELETE, exact: true }).click();
    const response = await deleted;
    // The body is attached, not asserted; the PG read below is the anchor.
    await testInfo.attach('delete', { contentType: 'application/json',
      body: JSON.stringify({ status: response.status(), request: response.request().postData() }) });
    expect(response.status()).toBe(200);
    // Straight after the response: the toast hides itself.
    await ui(page.getByText(deletedToast(first.name), { exact: true })).toBeVisible();
    await ui(page).toHaveURL(new RegExp(`${OBSERVE}/?$`));
  });

  await test.step('backend check: PG marks the first project deleted and keeps the second', async () => {
    // tfc/utils/base_model.py BaseModel.deleted, which tracer/services/project_deletion.py
    // soft_delete_projects sets. The hub-a name sorts before hub-b.
    const rows = await probe.pg<{ id: string; deleted: boolean }>(
      'SELECT id, deleted FROM tracer_project WHERE id IN ($1, $2) AND organization_id = $3 ORDER BY name',
      [first.id, second.id, actor.organizationId]);
    expect(rows).toEqual([{ id: first.id, deleted: true }, { id: second.id, deleted: false }]);
  });

  await test.step('UI + API: the nav item reopens the deleted first project; on reload the hub shows the not-found page, not a tab', async () => {
    await openHubFromNav(page);
    // Remembered from the link-out (InsightsHubPage.jsx rememberProject) and opened with no tab
    // (InsightsHubLanding.jsx). Until the reload the page may show the cached detail
    // (api/project/project-detail.js staleTime), so only the URL is read here, whatever tab it opens on.
    await ui(page).toHaveURL(new RegExp(`${HUB}/${first.id}(/[a-z]+)?$`));
    // A reload starts a fresh query cache, so this GET is the page's own.
    const read = browserRead(page, projectRead(first.id));
    await page.reload({ waitUntil: 'domcontentloaded' });
    const response = await read;
    expect([400, 404]).toContain(response.status());
    await ui(page.getByText(PROJECT_GONE, { exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: INSTANT_EVAL_TITLE, exact: true })).toHaveCount(0);
  });

  await test.step('UI: T on another project\'s Observe page, opened from Tracing, opens that project\'s Topics in the hub', async () => {
    await openInObserve(page, second);
    // The tab bar, and with it ObserveTabBar.jsx's keydown listener, is mounted.
    // No browserRead wait here: the project detail may come from cache.
    await ui(page.getByRole('button', { name: OBSERVE_INSIGHTS_TAB, exact: true })).toBeVisible();
    await ui(page.getByRole('link', { name: LINK_OUT, exact: true }))
      .toHaveAttribute('href', `${HUB}/${second.id}/topics`);
    // T is ignored while focus is in a field, a menu or an overlay (ObserveTabBar.jsx typingInto,
    // insideOverlay). The row clicked in Tracing unmounts with the list, so focus falls back to the
    // page body.
    await ui(page.locator('body')).toBeFocused();
    // ObserveTabBar.jsx handleKeyDown: T navigates to hubPath(projectId, topics) when topicsShortcut is on.
    await page.keyboard.press('t');
    await ui(page).toHaveURL(new RegExp(`${HUB}/${second.id}/topics$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
  });

  await test.step('browser check: the hub never called Instant eval or Insights', async () => {
    expect(instantEvalRequests).toEqual([]);
    expect(insightsRequests).toEqual([]);
  });
});

// A first visit drawn on a project page, in a browser of its own. Every way into the hub from outside
// it opens the pick page, the remembered project's default tab, or Topics (InsightsHubLanding.jsx;
// ObserveTabBar.jsx link-out and T), and moving to Ask inside the hub retires the strip
// (HubFirstVisitStrip.jsx), so the strip is read over Topics, where the link-out lands. Its denied
// names are FitTab's on any tab (HubFrame.jsx).
test('INSIGHTSHUB-E2E-023: a first visit to the Insights hub from a project\'s link-out shows the first-visit strip with live links, stacked at 320 CSS pixels', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-023', area: 'insights-hub',
    userGoal: 'On a first visit to the Insights hub, reached from a project in Tracing on a small phone\'s width, see how the project\'s Topics, Ask and Reports tabs fit together in the first-visit strip and open Reports from it',
    steps: ['create an Observe project through the API', 'sign in through the sign-in page',
      'open Tracing from the left nav and the project\'s row', 'narrow the window to 320 CSS pixels',
      'follow the project\'s Insights link-out', 'follow the strip\'s Reports link'],
    backendChecks: [
      'the project row exists in PG tracer_project under the actor org',
      'the capabilities API denies instant_eval and insights with LICENSE_MISSING',
    ],
    browserChecks: [
      'the project\'s "Open in Insights hub" link-out, marked Enterprise, links to /dashboard/insights/:id/topics',
      'the first hub page this browser opens, the project\'s Topics tab from that link-out, shows the Insights upgrade page and the first-visit strip with three live links, each named with ", Enterprise feature", to that project\'s Topics, Ask and Reports',
      'at 320 CSS pixels the strip stacks its three links one per row with each link\'s text inside it, and its Hide button is wholly in view',
      'the strip\'s Reports link opens /dashboard/insights/:id/reports with the Insights upgrade page and retires the strip',
      'the browser never requests an Instant eval or Insights endpoint',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in 2 × UI_READY 120 s, then five UI_READY stages 300 s (Tracing, the project's row, the
  // link-out at 320 CSS pixels, the strip at 320, its Reports link); seed, PG, capabilities read
  // and headroom 60 s. 120 + 300 + 60 = 480 s.
  test.setTimeout(480_000);
  page.setDefaultTimeout(UI_READY);
  // Its own test, so its own browser context: nothing of this actor's first visit or last project is
  // recorded there (HubFirstVisitStrip.jsx and hubContext.js keep both in the browser's localStorage).
  const instantEvalRequests = recordRequests(page, INSTANT_EVAL_API);
  const insightsRequests = recordRequests(page, INSIGHTS_API);

  const project = await test.step('seed: an Observe project in the actor org', () =>
    seedProject(actor, probe, testInfo, 'hub-strip'));
  await testInfo.attach('project', { contentType: 'application/json',
    body: JSON.stringify({ project, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });

  await test.step('backend check: the stack denies Instant eval and Insights for a missing licence', async () => {
    const caps = await actor.api.get<Capabilities>(CAPABILITIES);
    expect(caps.features.instant_eval).toMatchObject({ allowed: false, reason_code: DENIED });
    expect(caps.features.insights).toMatchObject({ allowed: false, reason_code: DENIED });
  });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands (config-global.js PATH_AFTER_LOGIN, under /dashboard/), sidebar and all.
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  const linkOut = page.getByRole('link', { name: LINK_OUT, exact: true });

  await test.step('UI: Tracing\'s row opens the project in Observe, whose link-out opens its Topics', async () => {
    // Wide, so the sidebar is inline (layouts/dashboard/index.jsx shows it as a drawer below md).
    await openInObserve(page, project);
    // ObserveTabBar.jsx hubLinkTab: the hub's default tab, Topics (insightsHubLinks.js defaultHubTab).
    await ui(linkOut).toHaveAttribute('href', `${HUB}/${project.id}/topics`);
  });

  await test.step('UI: at 320 CSS pixels, the link-out opens the hub with the strip\'s links live and stacked; its Reports link retires it', async () => {
    // Narrowed before the hub opens, so the strip is first drawn at 320: it shows once the project
    // loads (HubFrame.jsx, InsightsHubPage.jsx) and claims the first location it renders on.
    await page.setViewportSize(NARROW);
    await linkOut.click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${project.id}/topics$`));
    // routes/sections/dashboard.jsx: the Topics route sits behind the Insights capability gate.
    await expectUpgradePage(page, INSIGHTS_TITLE);
    const strip = page.getByRole('note', { name: STRIP, exact: true });
    await ui(strip).toBeVisible();
    const stripLinks = strip.getByRole('link');
    await ui(stripLinks).toHaveCount(3);
    await ui(stripLinks.nth(0)).toHaveAccessibleName(FIT_TOPICS);
    await ui(stripLinks.nth(0)).toHaveAttribute('href', `${HUB}/${project.id}/topics`);
    await ui(stripLinks.nth(1)).toHaveAccessibleName(FIT_ASK);
    await ui(stripLinks.nth(1)).toHaveAttribute('href', `${HUB}/${project.id}/ask`);
    await ui(stripLinks.nth(2)).toHaveAccessibleName(FIT_REPORTS);
    await ui(stripLinks.nth(2)).toHaveAttribute('href', `${HUB}/${project.id}/reports`);
    await expectStripStacksNarrow(page);
    await testInfo.attach('project-strip-320', { body: await page.screenshot(), contentType: 'image/png' });
    // A live link opens its tab, and that navigation retires the strip.
    await stripLinks.nth(2).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${project.id}/reports$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
    await expect(page.getByRole('note', { name: STRIP, exact: true })).toHaveCount(0);
  });

  await test.step('browser check: the hub never called Instant eval or Insights', async () => {
    expect(instantEvalRequests).toEqual([]);
    expect(insightsRequests).toEqual([]);
  });
});
