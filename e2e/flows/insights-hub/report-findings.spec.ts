import type { Page, Response } from '@playwright/test';
import { test, expect } from '../../lib/licensed-customer';
import { E2E } from '../../lib/env';
import { seedCompletedInsightsReport } from '../../lib/insights-report-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// The licensed customer's org may use Insights (lib/licensed-customer.ts), and the E2E
// frontend runs with VITE_INSIGHTS_HUB=on (e2e-ci.yml job env, written into config.js
// at container start). A run started in the stack ends failed at its first model
// call (OBS-E2E-063), so the completed report is seeded through the ORM
// (lib/insights-report-seed.ts). Every page and API read after that is the real
// one; nothing is stubbed.

// frontend/src/routes/paths.js insightsHub; InsightsView.jsx: ?report=<id>&run=<id>.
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

// The seeded report: two findings, one with a headline and one with only a
// detail, checked by the independent verifier (a v2 run's verification.status;
// result.engine names the contract, as the pipeline records it), with one more
// finding dropped by the checks (ee/agenthub/insights/report.py).
const QUESTION = 'Where does the agent fall short?';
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

/** The browser's own GET of one API path, never an independent request. */
function browserRead(page: Page, path: string): Promise<Response> {
  return page.waitForResponse((r: Response) => {
    const url = new URL(r.url());
    return url.origin === new URL(E2E.apiUrl).origin && url.pathname === path
      && r.request().method() === 'GET';
  }, { timeout: UI_READY });
}

test.use({ viewport: { width: 1600, height: 1100 } }); // the reports rail fits beside the report at ≥ 1440 (InsightsView.jsx RAIL_FITS_WIDTH)

test('INSIGHTSHUB-E2E-021: read a completed report\'s findings in the Insights hub and how they were checked', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-021', area: 'insights-hub',
    userGoal: 'Open a completed Insights report in the hub, scan its findings most severe first, open the one that has no headline, and see in "How this report was made" that an independent verifier checked them',
    steps: [
      'seed an Observe project with one saved report and one completed run whose findings were verified, one finding having no headline',
      'open the report\'s run in the Insights hub',
      'read the collapsed findings',
      'open the details of the finding that has no headline',
      'open "How this report was made"',
    ],
    backendChecks: [
      'the capabilities API allows insights for the licensed org',
      'PG tracer_insight_run holds the run, completed, in the actor org and the seeded project, with verification status verified',
      'the browser reads the run through the run detail API (200), and the response carries status completed and verification status verified',
    ],
    browserChecks: [
      'the findings list the high-severity finding first',
      'collapsed, the finding with no headline shows its first sentence and not the rest',
      'its Show details opens the rest and turns into Hide details',
      'no "could not be confirmed" warning shows under the findings',
      `the Checks row reads "${CHECKS}"`,
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(240_000); // Three UI_READY browser stages 180 s; seed, API/PG and headroom 60 s.
  page.setDefaultTimeout(UI_READY);

  const seeded = await test.step('seed: a completed, verified report in the actor org', async () =>
    seedCompletedInsightsReport({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      projectName: `e2e-hub-report-${testInfo.workerIndex}-${Date.now().toString(36)}`,
      question: QUESTION,
      result: RESULT,
    }));
  await testInfo.attach('seeded', { contentType: 'application/json',
    body: JSON.stringify({ ...seeded, organizationId: actor.organizationId }) });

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

  const findings = page.getByRole('region', { name: FINDINGS });
  const items = findings.getByRole('listitem');
  const leadOnly = items.filter({ hasText: LEAD });

  await test.step('UI + API: the hub opens the run and lists its findings, most severe first', async () => {
    const read = browserRead(page, runRead(seeded.runId));
    await page.goto(`${HUB}/${seeded.projectId}/reports?report=${seeded.configId}&run=${seeded.runId}`,
      { waitUntil: 'domcontentloaded' });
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
