import type { Page, Response } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { authInitScript } from '../../lib/auth';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { recordRequests, seedProject } from './hub-seed';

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

// frontend/src/routes/paths.js insightsHub and routes/sections/dashboard.jsx.
const HUB = '/dashboard/insights';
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
const STRIP_TABS = ['Topics', 'Ask', 'Reports'];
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

/**
 * At NARROW, the strip's three links stack, one per row, each with its rendered text inside
 * its own box, and Hide is wholly in view. The same for the pick page's disabled links and a
 * project page's live ones.
 */
async function expectStripStacksNarrow(page: Page): Promise<void> {
  expect(page.viewportSize()).toEqual(NARROW);
  const strip = page.getByRole('note', { name: STRIP, exact: true });
  await ui(strip).toBeVisible();
  const links = strip.getByRole('link');
  await ui(links).toHaveCount(STRIP_TABS.length);
  let previousBottom = Number.NEGATIVE_INFINITY;
  for (const [i, tab] of STRIP_TABS.entries()) {
    const link = links.nth(i);
    await ui(link).toHaveAccessibleName(new RegExp(`^${tab}, `));
    const row = await link.evaluate((element) => {
      const box = element.getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(element);
      const text = range.getBoundingClientRect();
      return {
        top: box.top, bottom: box.bottom, left: box.left, right: box.right,
        textTop: text.top, textBottom: text.bottom, textLeft: text.left, textRight: text.right,
      };
    });
    // 1px for subpixel layout; links side by side would overlap by a full row.
    expect(row.top, `${tab} starts on its own row`).toBeGreaterThanOrEqual(previousBottom - 1);
    expect(row.textLeft, `${tab}'s text starts inside it`).toBeGreaterThanOrEqual(row.left - 1);
    expect(row.textRight, `${tab}'s text ends inside it`).toBeLessThanOrEqual(row.right + 1);
    expect(row.textTop, `${tab}'s text starts inside it`).toBeGreaterThanOrEqual(row.top - 1);
    expect(row.textBottom, `${tab}'s text ends inside it`).toBeLessThanOrEqual(row.bottom + 1);
    previousBottom = row.bottom;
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
    userGoal: 'Open the Insights hub from the left nav or from a project\'s tab bar (link-out, or the T key), pick a project, use \'How they fit together\' to see how its Topics, Ask and Reports tabs and their hand-offs relate and jump to one, move between tabs and to another project, and come back to the last project; a link to a missing project shows a not-found page instead of a tab',
    steps: ['create two Observe projects through the API', 'open the Insights hub from the left nav',
      'read the pick page\'s first-visit strip, then narrow the window to 320 CSS pixels and back',
      'open the first project from its card',
      'open "How they fit together" from the ⓘ beside the title, then follow its Reports link',
      'switch to the Ask tab in the tab row', 'type the second project\'s name in the picker and pick it',
      'open the Insights hub from the left nav again',
      'open the first project in Observe, hover its Insights link-out to read the tooltip, then follow the link',
      'open the second project in Observe and press T',
      'open a hub link to a project that does not exist',
      'in a fresh browser at 320 CSS pixels, open the second project\'s Ask tab directly and follow its strip\'s Reports link'],
    backendChecks: [
      'both project rows exist in PG tracer_project under the actor org',
      'the capabilities API denies instant_eval and insights with LICENSE_MISSING',
      'the hub reads each project it opens through the project detail API (200), and a missing project through the same API (404 or the legacy 400)',
    ],
    browserChecks: [
      'the OBSERVE nav item Insights links to /dashboard/insights and carries the Enterprise mark, since both hub features are denied',
      'the loaded picker shows the first-visit strip with three disabled links; opening a project from its card retires it',
      'clicking a project\'s card opens /dashboard/insights/:id/topics with the Insights upgrade page, and the Topics, Ask and Reports tabs all carry the Enterprise mark',
      'at 320 CSS pixels the strip, on the pick page and on a project page opened directly in a fresh browser, stacks its three links one per row with each link\'s text inside it, and its Hide button is wholly in view',
      'on the Topics tab, the ⓘ "How they fit together" opens a dialog of that name whose links are exactly "Topics, What\'s happening?, Enterprise feature" → /dashboard/insights/:id/topics (aria-current="page"), "Ask, Is this happening?, Enterprise feature" → /dashboard/insights/:id/ask and "Reports, Why is it happening?, Enterprise feature" → /dashboard/insights/:id/reports',
      'the dialog\'s Hand-offs list reads exactly "Topics to Ask: Check one thing", "Topics to Reports: Explain a topic"',
      'its Reports link closes the dialog and opens /dashboard/insights/:id/reports with the Insights upgrade page; the first-visit strip is gone and the ⓘ stays',
      'the Ask tab, from Reports, opens /dashboard/insights/:id/ask with the Instant eval upgrade page',
      'the picker shows the open project, picks one by typed name, keeps the Ask tab when it opens the second project, and toasts "Showing <name>"',
      'opening the hub from the nav again lands on the second project\'s Topics tab, with no first-visit strip',
      'the project tab bar keeps its Insights tab, and its "Open in Insights hub" link-out, marked Enterprise like that tab, opens /dashboard/insights/:id/topics',
      'the link-out\'s tooltip reads "Enterprise feature · Opens Insights for <project name>: Topics, Ask and Reports · Press T"',
      'on another project\'s Observe page, pressing T opens /dashboard/insights/<that id>/topics with the Insights upgrade page',
      'a link to a missing project shows the not-found page and neither upgrade page',
      'a fresh browser opening a project directly shows the strip with the three links live, to that project\'s Topics, Ask and Reports, and its Reports link opens Reports and retires the strip',
      'the browser never requests an Instant eval or Insights endpoint',
    ],
  }),
}, async ({ page, browser, actor, probe }, testInfo) => {
  // The former ceiling, 360 s (seven UI_READY browser stages share 300 s; API/PG and headroom
  // 60 s), plus one UI_READY for each added stage: the popover and its Reports link, the T key,
  // the tooltip folded into the link-out stage, the pick page's strip at 320 CSS pixels, and the
  // fresh browser's page load and Reports link. 360 + 6 × 60 = 720 s. No poll budget: nothing
  // waits on a collector, Temporal or CDC table.
  test.setTimeout(720_000);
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
    await page.getByRole('list', { name: 'Projects' })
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

  await test.step('UI: a project\'s Insights link-out names it in its tooltip and opens it in the hub; its Insights tab stays', async () => {
    await page.goto(`/dashboard/observe/${first.id}/llm-tracing?tab=traces&selectedTab=trace`,
      { waitUntil: 'domcontentloaded' });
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

  await test.step('UI: T on another project\'s Observe page opens that project\'s Topics in the hub', async () => {
    await page.goto(`/dashboard/observe/${second.id}/llm-tracing?tab=traces&selectedTab=trace`,
      { waitUntil: 'domcontentloaded' });
    // The tab bar, and with it the keydown listener (ObserveTabBar.jsx:337-386), is mounted.
    // No browserRead wait here: the project detail may come from cache.
    await ui(page.getByRole('button', { name: OBSERVE_INSIGHTS_TAB, exact: true })).toBeVisible();
    await ui(page.getByRole('link', { name: LINK_OUT, exact: true }))
      .toHaveAttribute('href', `${HUB}/${second.id}/topics`);
    // T is ignored while a field, menu or overlay holds focus (ObserveTabBar.jsx:126-154, :339,
    // :355). The only autoFocus in the Observe header sits in the closed project dropdown
    // (ObserveHeader.jsx:341-347), so nothing should hold focus.
    await expect.poll(() => page.evaluate(() => document.activeElement?.tagName), { timeout: UI_READY })
      .toBe('BODY');
    // ObserveTabBar.jsx:352-359: T navigates to hubPath(projectId, topics) when topicsShortcut.
    await page.keyboard.press('t');
    await ui(page).toHaveURL(new RegExp(`${HUB}/${second.id}/topics$`));
    await expectUpgradePage(page, INSIGHTS_TITLE);
  });

  await test.step('UI + API: a link to a missing project shows the not-found page, not a tab', async () => {
    const missing = randomUUID();
    const read = browserRead(page, projectRead(missing));
    await page.goto(`${HUB}/${missing}/reports`, { waitUntil: 'domcontentloaded' });
    const response = await read;
    expect([400, 404]).toContain(response.status());
    await ui(page.getByText(PROJECT_GONE, { exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: INSIGHTS_TITLE, exact: true })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: INSTANT_EVAL_TITLE, exact: true })).toHaveCount(0);
  });

  // A browser of its own, so this actor's first visit is not yet recorded there.
  let freshInstantEvalRequests: string[] = [];
  let freshInsightsRequests: string[] = [];
  await test.step('UI: a fresh visit straight to a project shows the strip with live links, stacked at 320 CSS pixels', async () => {
    const fresh = await browser.newContext({ baseURL: E2E.appUrl, viewport: NARROW });
    try {
      await fresh.addInitScript(authInitScript, {
        access: actor.tokens.access,
        refresh: actor.tokens.refresh,
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
      });
      const visit = await fresh.newPage();
      visit.setDefaultTimeout(UI_READY);
      freshInstantEvalRequests = recordRequests(visit, INSTANT_EVAL_API);
      freshInsightsRequests = recordRequests(visit, INSIGHTS_API);
      await visit.goto(`${HUB}/${second.id}/ask`, { waitUntil: 'domcontentloaded' });
      await expectUpgradePage(visit, INSTANT_EVAL_TITLE);
      const strip = visit.getByRole('note', { name: STRIP, exact: true });
      await ui(strip).toBeVisible();
      const stripLinks = strip.getByRole('link');
      await ui(stripLinks).toHaveCount(3);
      await ui(stripLinks.nth(0)).toHaveAccessibleName(FIT_TOPICS);
      await ui(stripLinks.nth(0)).toHaveAttribute('href', `${HUB}/${second.id}/topics`);
      await ui(stripLinks.nth(1)).toHaveAccessibleName(FIT_ASK);
      await ui(stripLinks.nth(1)).toHaveAttribute('href', `${HUB}/${second.id}/ask`);
      await ui(stripLinks.nth(2)).toHaveAccessibleName(FIT_REPORTS);
      await ui(stripLinks.nth(2)).toHaveAttribute('href', `${HUB}/${second.id}/reports`);
      await expectStripStacksNarrow(visit);
      await testInfo.attach('project-strip-320', { body: await visit.screenshot(), contentType: 'image/png' });
      // A live link opens its tab, and that navigation retires the strip.
      await stripLinks.nth(2).click();
      await ui(visit).toHaveURL(new RegExp(`${HUB}/${second.id}/reports$`));
      await expectUpgradePage(visit, INSIGHTS_TITLE);
      await expect(visit.getByRole('note', { name: STRIP, exact: true })).toHaveCount(0);
    } finally {
      await fresh.close();
    }
  });

  await test.step('browser check: the hub never called Instant eval or Insights', async () => {
    expect(instantEvalRequests).toEqual([]);
    expect(insightsRequests).toEqual([]);
    // Nor did the fresh browser.
    expect(freshInstantEvalRequests).toEqual([]);
    expect(freshInsightsRequests).toEqual([]);
  });
});
