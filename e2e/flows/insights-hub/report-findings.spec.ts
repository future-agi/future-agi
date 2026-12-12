import type { Frame, Page, Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { E2E } from '../../lib/env';
import { seedCompletedInsightsReport } from '../../lib/insights-report-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// The licensed customer signs in through the page (lib/licensed-page-sign-in.ts): the browser
// starts signed out, and the actor's org may use Insights. The E2E frontend runs with
// VITE_INSIGHTS_HUB=on (e2e-ci.yml job env, written into config.js
// at container start). A run started in the stack ends failed at its first model
// call (OBS-E2E-063), so the completed report is seeded through the ORM
// (lib/insights-report-seed.ts). Every page and API read after that is the real
// one; nothing is stubbed.

// frontend/src/routes/paths.js insightsHub. With no report in the URL, InsightsView.jsx opens the
// newest report and ReportPage.jsx reads its latest run.
const HUB = '/dashboard/insights';
// utils/axios.js insightsRun (tracer/urls.py InsightRunDetailView).
const runRead = (id: string) => `/tracer/insights/runs/${id}/`;
// src/hooks/useCapabilities.js reads this.
const CAPABILITIES = '/api/capabilities/';
// Findings.jsx: the findings section, a finding's chevron, and the warning a
// finding set that did not hold up shows under the findings.
const FINDINGS = 'Findings';
const SHOW_DETAILS = 'Show details';
const HIDE_DETAILS = 'Hide details';
const NOT_CONFIRMED = /could not be confirmed/;
// MethodNote.jsx: the section's toggle and its Checks row.
const METHOD = 'How this report was made';
const CHECKS_VALUE = '#insights-method dt:text-is("Checks") + dd';
// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });
// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path insightsHub.root).
// Locator as flows/insights-hub/hub.spec.ts openHubFromNav.
const NAV_ITEM = /^Insights/;
// insights-hub/PickProject.jsx: the pick page's h2, on whichever tab the hub lands.
const PICK_TITLE = 'Pick a project';
// insights-hub/PickProject.jsx ProjectCards: <ul aria-label="Projects">; each card is a link named by
// aria-label={project.name}.
const PROJECTS = 'Projects';
// insights-hub/HubFrame.jsx: the tab row (role="navigation", aria-label "Insights tabs");
// components/observe-tabs/FixedTab.jsx names an allowed tab by its label alone.
const TAB_ROW = 'Insights tabs';
const REPORTS_TAB = 'Reports';
// projects/Insights/ReportRail.jsx: <nav aria-label="Reports">, expanded at >= 1440 px; a report's
// card is a link named "Open report <name>", aria-current="page" while it is the open report.
const RAIL = 'Reports';

// The seeded report: two findings, one with a headline and one with only a
// detail, checked by the independent verifier (a v2 run's verification.status;
// result.engine names the contract, as the pipeline records it), with one more
// finding dropped by the checks (ee/agenthub/insights/report.py).
const QUESTION = 'Where does the agent fall short?';
// lib/insights-report-seed.ts names the saved report by its question.
const OPEN_REPORT = `Open report ${QUESTION}`;
const HIGH_HEADLINE = 'Order lookups stall when the order number is already given.';
const HIGH_DETAIL = 'The agent asks for the order number again in three conversations.';
const LEAD = 'Shipping questions get a generic answer.';
const REST = 'The agent never reads the tracking status back to the customer.';
const CHECKS = '2 findings verified · 1 dropped';
const RESULT = {
  totals: { count: 5, sessions: 5 },
  excluded: 0,
  failed: 0,
  skipped: 0,
  categories: [
    { id: 'e2e-orders', name: 'Order lookups stall', description: '', level: 1, parent_id: null,
      status: 'active', stats: { count: 3, share: 0.6, sessions: 3 }, notable: [] },
    { id: 'e2e-shipping', name: 'Shipping questions go unanswered', description: '', level: 1,
      parent_id: null, status: 'active', stats: { count: 2, share: 0.4, sessions: 2 }, notable: [] },
  ],
  summary: {
    title: QUESTION,
    // In the summary's order the medium finding comes first; the hub lists the most severe first.
    findings: [
      { headline: '', detail: `${LEAD} ${REST}`, action: '', severity: 'medium',
        category_ids: ['e2e-shipping'], refs: [], evidence: [] },
      { headline: HIGH_HEADLINE, detail: HIGH_DETAIL, action: '', severity: 'high',
        category_ids: ['e2e-orders'], refs: [], evidence: [] },
    ],
    highlights: [],
    examples: [],
    dropped_points: 1,
    verification: { status: 'verified', numbers: true, quotes: false, audit: true },
  },
  engine: { kind: 'omega', contract: 'insights-agent/v2' },
};

interface Capabilities { features: Record<string, { allowed: boolean; reason_code: string | null }> }
interface RunRow { id: string; status: string; organization_id: string; project_id: string; verifier: string | null }
interface RunBody { result: { status: string; result: { summary: { verification: { status: string } } } } }

/** Match a GET that starts in the new document. A background refresh from the
 * preceding Topics page may finish after reload starts, but Chromium discards
 * its body with the old document. Waiting for a response alone races that read.
 */
async function browserReadAfterReload(page: Page, path: string, timeout: number): Promise<Response> {
  let committed = false;
  const didNavigate = (frame: Frame) => {
    if (frame === page.mainFrame()) committed = true;
  };
  page.on('framenavigated', didNavigate);
  try {
    const request = await page.waitForRequest((candidate) => {
      if (!committed || candidate.method() !== 'GET') return false;
      const url = new URL(candidate.url());
      return url.origin === new URL(E2E.apiUrl).origin && url.pathname === path;
    }, { timeout });
    const response = await request.response();
    if (!response) throw new Error('The reloaded report request did not receive a response');
    return response;
  } finally {
    page.off('framenavigated', didNavigate);
  }
}

/**
 * A wait armed ahead of the action that answers it. The no-op catch only stops an earlier failure
 * from also surfacing as an unhandled rejection when the page closes; awaiting it still throws.
 */
function armed<T>(wait: Promise<T>): Promise<T> {
  wait.catch(() => undefined);
  return wait;
}

test.use({ viewport: { width: 1600, height: 1100 } }); // the reports rail fits beside the report at ≥ 1440 (InsightsView.jsx RAIL_FITS_WIDTH)

test('INSIGHTSHUB-E2E-021: read a completed report\'s findings in the Insights hub and how they were checked', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-021', area: 'insights-hub',
    userGoal: 'Open a completed Insights report in the hub, scan its findings most severe first, open the one that has no headline, and see in "How this report was made" that an independent verifier checked them',
    steps: [
      'seed an Observe project with one saved report and one completed run whose findings were verified, one finding having no headline',
      'sign in through the sign-in page',
      'open Insights from the sidebar',
      'open the seeded project\'s card on the hub\'s pick page',
      'choose Reports in the hub\'s tab row',
      'reload the report',
      'read the collapsed findings',
      'open the details of the finding that has no headline',
      'open "How this report was made"',
    ],
    backendChecks: [
      'the capabilities API allows insights for the licensed org',
      'PG tracer_insight_run holds the run, completed, in the actor org and the seeded project, with verification status verified',
      'once the report is reloaded, its Reports page reads the report\'s latest run through the run detail API (200), and the response carries status completed and verification status verified',
    ],
    browserChecks: [
      'the sidebar\'s Insights links to /dashboard/insights and, with no remembered project, opens the "Pick a project" page',
      'with the project opened from its card, the tab row\'s Reports shows /dashboard/insights/:id/reports with the project\'s newest report open unasked: the URL names it, and its rail card "Open report <question>" is the current one (aria-current page)',
      'a reload of that URL opens the same report, its rail card still the current one',
      'the findings list the high-severity finding first',
      'collapsed, the finding with no headline shows its first sentence and not the rest',
      'its Show details opens the rest and turns into Hide details',
      'no "could not be confirmed" warning shows under the findings',
      `the Checks row reads "${CHECKS}"`,
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Ten UI_READY browser stages 600 s: the sign-in, counted twice (its goto under the default
  // timeout and signInThroughPage's own wait); the sidebar to the pick page; the project's card;
  // the tab row's Reports; the reload; the findings list; the collapsed finding; Show details;
  // "How this report was made". The run read is armed just before the reload with 2 * UI_READY:
  // the reloaded page makes it as the report opens, so it has to answer within the reload and
  // findings stages' two budgets. Seed (ORM in the backend container), API/PG and headroom 60 s.
  test.setTimeout(660_000);
  page.setDefaultTimeout(UI_READY);
  const projectName = `e2e-hub-report-${testInfo.workerIndex}-${Date.now().toString(36)}`;

  const seeded = await test.step('seed: a completed, verified report in the actor org', async () =>
    seedCompletedInsightsReport({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      projectName,
      question: QUESTION,
      result: RESULT,
    }));
  await testInfo.attach('seeded', { contentType: 'application/json',
    body: JSON.stringify({ ...seeded, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      actorEmail: actor.email }) });

  await test.step('backend check: Insights is allowed, and PG holds the completed, verified run', async () => {
    const caps = await actor.api.get<Capabilities>(CAPABILITIES);
    expect(caps.features.insights).toMatchObject({ allowed: true });
    const rows = await probe.pg<RunRow>(
      `SELECT id::text AS id, status, organization_id::text AS organization_id,
              project_id::text AS project_id, result #>> '{summary,verification,status}' AS verifier
       FROM tracer_insight_run WHERE config_id = $1 AND deleted = false`,
      [seeded.configId]);
    expect(rows).toEqual([{ id: seeded.runId, status: 'completed', organization_id: actor.organizationId,
      project_id: seeded.projectId, verifier: 'verified' }]);
  });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands (lib/page-sign-in.ts; harness/licensed-page-sign-in.spec.ts).
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the sidebar\'s Insights opens the "Pick a project" page', async () => {
    // Scoped to the nav landmarks, so a link in page content that starts with "Insights" cannot match.
    const item = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });
    await ui(item).toHaveAttribute('href', HUB);
    await item.click();
    // The heading, not the landing URL: a new browser context remembers no project
    // (insights-hub/hubContext.js), and which tab's pick page the hub opens depends on its flags.
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
  }, { timeout: UI_READY });

  await test.step('UI: the seeded project\'s card on the pick page opens it in the hub', async () => {
    await page.getByRole('list', { name: PROJECTS, exact: true })
      .getByRole('link', { name: projectName, exact: true }).click();
    // Unanchored: the card opens the pick page's tab (PickProject.jsx ProjectCard, hubPath(id, tab)).
    await ui(page).toHaveURL(new RegExp(`${HUB}/${seeded.projectId}/`));
  }, { timeout: UI_READY });

  const rail = page.getByRole('navigation', { name: RAIL, exact: true });

  await test.step('UI: the tab row\'s Reports shows the project\'s newest report, its rail card the current one', async () => {
    // Where the pick already opened Reports, this click changes nothing (HubFrame.jsx handleTab
    // returns on the open tab); where it opened Topics, it opens Reports.
    await page.getByRole('navigation', { name: TAB_ROW, exact: true })
      .getByRole('button', { name: REPORTS_TAB, exact: true }).click();
    await ui(page).toHaveURL(
      new RegExp(`${HUB}/${seeded.projectId}/reports\\?(.*&)?report=${seeded.configId}(&|$)`));
    // Not clicked: the card is asserted as the state the hub reaches by itself.
    await ui(rail.getByRole('link', { name: OPEN_REPORT, exact: true })).toHaveAttribute('aria-current', 'page');
  }, { timeout: UI_READY });

  // Armed just before the reload, which starts the page with an empty query cache, so the reloaded
  // report's own read (ReportPage.jsx useInsightsRun) answers it. The Topics tab the card opened
  // reads the same run under the same query key (topics/topicsApi.js useTopicsOverview, for this
  // seed's sessions report on the failures lens), so a read armed before the card could be Topics',
  // and one armed after the Reports click may never be sent while the cached run is still fresh.
  // Two UI_READY: it spans the reload and the findings stage.
  const read = armed(browserReadAfterReload(page, runRead(seeded.runId), 2 * UI_READY));

  await test.step('UI: a reload of the report opens it again, its rail card the current one', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(page).toHaveURL(
      new RegExp(`${HUB}/${seeded.projectId}/reports\\?(.*&)?report=${seeded.configId}(&|$)`));
    await ui(rail.getByRole('link', { name: OPEN_REPORT, exact: true })).toHaveAttribute('aria-current', 'page');
  }, { timeout: UI_READY });

  const findings = page.getByRole('region', { name: FINDINGS });
  const items = findings.getByRole('listitem');
  const leadOnly = items.filter({ hasText: LEAD });

  await test.step('UI + API: the reloaded report reads its latest run, and the findings list most severe first', async () => {
    const response = await read;
    expect(response.status()).toBe(200);
    const body = await response.json() as RunBody;
    expect(body.result.status).toBe('completed');
    expect(body.result.result.summary.verification.status).toBe('verified');
    await ui(items).toHaveCount(2);
    await ui(items.first()).toContainText(HIGH_HEADLINE);
    await expect(findings.getByText(NOT_CONFIRMED)).toHaveCount(0);
  });

  await test.step('UI: collapsed, the finding with no headline shows its first sentence only', async () => {
    await ui(leadOnly).toHaveCount(1);
    await ui(leadOnly.getByText(LEAD, { exact: true })).toBeVisible();
    await expect(leadOnly.getByText(REST, { exact: true })).toHaveCount(0);
    await expect(findings.getByText(HIGH_DETAIL, { exact: true })).toHaveCount(0);
    await testInfo.attach('findings-collapsed', { body: await page.screenshot(), contentType: 'image/png' });
  });

  await test.step('UI: its Show details opens the rest', async () => {
    const toggle = leadOnly.getByRole('button', { name: SHOW_DETAILS, exact: true });
    await ui(toggle).toHaveAttribute('aria-expanded', 'false');
    await toggle.click();
    await ui(leadOnly.getByText(REST, { exact: true })).toBeVisible();
    await ui(leadOnly.getByRole('button', { name: HIDE_DETAILS, exact: true }))
      .toHaveAttribute('aria-expanded', 'true');
  });

  await test.step('UI: "How this report was made" says the verifier checked the findings', async () => {
    const method = page.getByRole('button', { name: METHOD, exact: true });
    await method.click();
    await ui(method).toHaveAttribute('aria-expanded', 'true');
    await ui(page.locator(CHECKS_VALUE)).toHaveText(CHECKS);
    await testInfo.attach('method-note', { body: await page.screenshot(), contentType: 'image/png' });
  });
});
