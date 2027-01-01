import { request } from '@playwright/test';
import type { Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The licensed customer signs in through the page (lib/licensed-page-sign-in.ts): the browser starts
// signed out, and the actor's org may use Insights (e2e/stack/backend/settings_e2e.py), so the hub's
// Insights tab mounts the report pages instead of the upgrade page INSIGHTSHUB-E2E-001 pins.
// This install can't run a report at all: Insights reads with Future AGI's managed models by default
// (ee/agenthub/insights/llm.py model_for, no INSIGHTS_FAST_MODEL or INSIGHTS_THINKING_MODEL here),
// and the stack sets no EE_LICENSE_KEY (docker-compose.yml defaults it empty, e2e/stack adds none),
// so the run-start preflight (llm.py setup_refusal, through tracer/ee_boundary.py
// insights_setup_refusal) refuses before anything is saved. This flow proves the form is counted at
// the sample size picked in the hub, and that the refusal is said, kept and nothing is saved.

// frontend/src/routes/paths.js insightsHub and routes/sections/dashboard.jsx.
const HUB = '/dashboard/insights';
// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path
// insightsHub.root). Locator as flows/insights-hub/hub.spec.ts openHubFromNav.
const NAV_ITEM = /^Insights/;
// insights-hub/PickProject.jsx: the hub's pick page, titled by an h2.
const PICK_TITLE = 'Pick a project';
// insights-hub/HubFrame.jsx ProjectPicker: the header's picker (aria-label "Project"), one option
// per project, named by the project's name (api/errorFeed/error-feed.js useObserveProjectList).
// Locator as flows/insights-hub/hub.spec.ts pickProject; insights-hub/__tests__/InsightsHubPage.test.jsx
// drives the same select by these roles.
const PICKER = 'Project';
// insights-hub/HubFrame.jsx: the tab row (role="navigation", aria-label "Insights tabs");
// components/observe-tabs/FixedTab.jsx names an allowed tab by its label alone.
const TAB_ROW = 'Insights tabs';
const REPORTS_TAB = 'Insights';
// insightsApi.js fetchScopeCount (axios.js insightsEstimate) and startRun
// (axios.js insightsRuns). Only estimate bodies with a unit are population counts;
// the page also posts {project_id, action} there for its action credits.
const ESTIMATE = '/tracer/insights/estimate/';
const RUNS = '/tracer/insights/runs/';
// ReportRail.jsx: the rail is a "Reports" nav whose New report is a button,
// expanded or collapsed. NewReport.jsx: the page title, the hub's unit group
// ("Analyse each"), the unit buttons (observePopulation.js UNITS[*].title),
// the sample picker (aria-label "Sample size: <n> <unit>") and the primary action.
const RAIL = 'Reports';
const NEW_REPORT = 'New report';
const UNIT_GROUP = 'Analyse each';
const SAMPLE_PICKER = /^Sample size: /;
const RUN_REPORT = 'Run report';
// insightsScope.js SAMPLE_SIZES and DEFAULT_SAMPLE_SIZE (300): the size picked
// is one the form does not start on, so a pick that never reaches the request
// sends 300. The menu item (SampleSizePicker.jsx) carries "all" beside 50 once
// the scope holds 50 or fewer, as the design lists the sizes.
const PICKED_SAMPLE = 50;
const PICKED_ITEM = /^50(\s*all)?$/;
// Two traces sent now, so the form's default window holds them and Run is not
// blocked on an empty scope.
const TRACES = 2;
// The preflight's refusal: ee/agenthub/insights/llm.py LICENSE and
// _MANAGED_REFUSALS["NO_ENTERPRISE_LICENSE"]. The estimate carries it as
// setup_problem {code, message} (tracer/views/insights.py InsightEstimateView),
// NewReport.jsx shows the message as the footer's reason, and runs/ answers 503
// with it as message and the code as code (InsightRunCreateView, GeneralMethods
// custom_error_response → tfc/utils/api_errors.py build_error_envelope).
const SETUP_CODE = 'license';
const SETUP_REFUSAL = 'Insights couldn\'t use Future AGI\'s managed models: they need an Enterprise '
  + 'license. Add one in Settings → License, or set INSIGHTS_FAST_MODEL and INSIGHTS_THINKING_MODEL '
  + 'to models your own gateway serves.';
// NewReport.jsx blockedEstimate: what the run would take stays in the footer beside the reason
// (its own line, data-testid report-blocked-estimate), as the design's footer keeps its time line.
// Two traces take insightsFormat.js estimateMinutes' least, 2 minutes; this stack bills nothing.
const BLOCKED_ESTIMATE = 'about 2 minutes · it keeps running if you leave';
// The question the form starts with on the Usage lens (insightsLenses.js), the
// run body's config as insightsScope.js buildRunPayload writes it for this form.
const QUESTION = 'What are people asking for?';
// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

type Envelope<T> = { status: boolean; result: T };
type SpanProject = { id: string; project_id: string };
type CountBody = { project_id?: string; unit?: string; sample_size?: number };
type CountResult = { population: number; setup_problem?: { code: string; message: string } | null };
type Refusal = { status: boolean; code: string; message: string };

test.use({ viewport: { width: 1600, height: 1100 } }); // the reports rail shows expanded at ≥ 1440 (InsightsView.jsx RAIL_FITS_WIDTH)

test('INSIGHTSHUB-E2E-020: a new report from the Insights hub is counted at the picked sample size, and an install that cannot run reports refuses it before saving', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-020', area: 'insights-hub',
    userGoal: 'Open a project\'s Insights tab in the Insights hub, start a New report on Traces and pick a sample size other than the default, and, on an install whose Insights models need a license it does not have, see Run report kept off with the reason, so no report is started that would fail',
    steps: [
      'seed two traces in a minted project through the collector',
      'sign in through the sign-in page',
      'open Insights from the sidebar',
      'pick the project on the hub\'s pick page',
      'choose Insights in the hub\'s tab row',
      'choose New report in the reports rail',
      'choose Traces under "Analyse each"',
      'open the sample picker and choose 50',
      'read the footer: Run report is off, with the license reason',
    ],
    backendChecks: [
      'ClickHouse spans FINAL holds every seeded span under one project',
      'POST /tracer/insights/estimate/ is re-sent for traces with sample_size 50 after the pick, counts the two seeded traces and carries setup_problem {code license, message the license refusal}',
      'POST /tracer/insights/runs/ with the body the form would send answers 503 with code license and the same message, and the page itself sends none',
      'PG holds no insights config and no run for the project under the actor org',
    ],
    browserChecks: [
      'the hub\'s Insights tab opens the report pages, not the upgrade page',
      'New report opens /dashboard/insights/:id/reports?new=1 with the New report form',
      'once the count at the picked size is in, Run report is disabled and the footer reads the license refusal, with the run\'s time on the line under it',
      'the sidebar\'s Insights links to /dashboard/insights and, with no remembered project, opens the hub\'s "Pick a project" page',
      'picking the project opens the hub at /dashboard/insights/:id/, and after Insights in the tab row the page is /dashboard/insights/:id/reports',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 s + nine UI_READY browser waits 540 s (sign-in counted twice: the helper's own
  // wait and the dashboard URL; sidebar to the pick page; the pick; Insights in the tab row and the
  // rail; form; re-count; the footer's reason; Run off) + seeding, API and PG headroom 45 s = 600 s.
  test.setTimeout(600_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-hub-report-${suffix}`;
  const spanIds: string[] = [];

  await test.step('seed: two traces in a minted project', async () => {
    const req = await request.newContext();
    try {
      for (let turn = 0; turn < TRACES; turn++) {
        const trace = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
          childAttributes: { 'fi.span.kind': 'llm' } });
        spanIds.push(...trace.spanIds);
      }
    } finally {
      await req.dispose();
    }
  });

  const projectId = await test.step('backend check 1: the spans land under one project', async () => {
    const idsLiteral = spanIds.map(id => `'${id}'`).join(','); // harness-generated 16-hex ids, not request input
    let facts: SpanProject[] = [];
    await expect.poll(async () => {
      facts = await probe.ch<SpanProject>(
        `SELECT id, toString(project_id) AS project_id FROM spans FINAL WHERE id IN (${idsLiteral})`);
      return facts.map(row => row.id).sort();
    }, POLL.SPAN_VISIBLE).toEqual([...spanIds].sort());
    const projectIds = [...new Set(facts.map(row => row.project_id))];
    expect(projectIds).toHaveLength(1);
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      projectId: projectIds[0], projectName, organizationId: actor.organizationId,
      workspaceId: actor.workspaceId, spanIds,
    }) });
    return projectIds[0];
  });

  // Every population count the form sends, as the browser sent it, and every run start.
  const counts: CountBody[] = [];
  const starts: string[] = [];
  const isCount = (req: Request) => req.method() === 'POST' && new URL(req.url()).pathname === ESTIMATE
    && typeof (req.postDataJSON() as CountBody).unit === 'string';
  page.on('request', req => {
    if (isCount(req)) counts.push(req.postDataJSON() as CountBody);
    if (req.method() === 'POST' && new URL(req.url()).pathname === RUNS) starts.push(req.url());
  });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands (harness/licensed-page-sign-in.spec.ts).
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the sidebar\'s Insights opens the hub\'s pick page', async () => {
    // Scoped to the nav landmarks, so a link in page content that starts with "Insights" cannot match.
    const item = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });
    await ui(item).toHaveAttribute('href', HUB);
    await item.click();
    // A new browser context remembers no project (insights-hub/hubContext.js), so the hub opens a pick page.
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
  }, { timeout: UI_READY });

  await test.step('UI: picking the project opens it in the hub', async () => {
    await page.getByRole('combobox', { name: PICKER }).click();
    await page.getByRole('option', { name: projectName, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/`));
  }, { timeout: UI_READY });

  await test.step('UI: Insights in the tab row shows the reports rail, and the rail\'s New report opens the form', async () => {
    // Where the pick already opened that tab, this click changes nothing (insights-hub/HubFrame.jsx
    // handleTab returns on the open tab); where it opened another one, it opens Insights.
    await page.getByRole('navigation', { name: TAB_ROW, exact: true })
      .getByRole('button', { name: REPORTS_TAB, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/reports(\\?|$)`));
    const rail = page.getByRole('navigation', { name: RAIL, exact: true });
    await ui(rail).toBeVisible();
    await rail.getByRole('button', { name: NEW_REPORT, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/reports\\?(.*&)?new=1(&|$)`));
    await ui(page.getByRole('heading', { name: NEW_REPORT, exact: true })).toBeVisible();
  });

  const run = page.getByRole('button', { name: RUN_REPORT, exact: true });

  const recount = await test.step('UI: Traces, then a sample of 50, is counted again at that size', async () => {
    const traces = page.getByRole('group', { name: UNIT_GROUP }).getByRole('button', { name: 'Traces', exact: true });
    await traces.click();
    await ui(traces).toHaveAttribute('aria-pressed', 'true');
    const counted = page.waitForResponse(res => isCount(res.request())
      && (res.request().postDataJSON() as CountBody).unit === 'traces'
      && (res.request().postDataJSON() as CountBody).sample_size === PICKED_SAMPLE, { timeout: UI_READY });
    await page.getByRole('button', { name: SAMPLE_PICKER }).click();
    await page.getByRole('menu').getByRole('menuitem', { name: PICKED_ITEM }).click();
    const response = await counted;
    expect(response.ok()).toBe(true);
    return response;
  });

  await test.step('backend check 2: the count went out again for traces at the picked size, with the setup refusal', async () => {
    expect(recount.request().postDataJSON()).toMatchObject({ project_id: projectId, unit: 'traces', sample_size: PICKED_SAMPLE });
    const body = await recount.json() as Envelope<CountResult>;
    await testInfo.attach('counts', { contentType: 'application/json', body: JSON.stringify({ counts, estimate: body }) });
    // The traces grid's count (instant_eval_rows.py count_population →
    // trace_list.py build_count_query) reads spans or trace_count_rollup, which
    // a materialized view fills from spans: visible with the spans above.
    expect(body.result.population).toBe(TRACES);
    expect(body.result.setup_problem).toEqual({ code: SETUP_CODE, message: SETUP_REFUSAL });
    // The last count before the footer is read is the picked size, not the form's default.
    const traceCounts = counts.filter(c => c.project_id === projectId && c.unit === 'traces');
    expect(traceCounts[traceCounts.length - 1]?.sample_size).toBe(PICKED_SAMPLE);
  });

  await test.step('UI: Run report is off, and the footer says why', async () => {
    // NewReport.jsx: the setup refusal is the first blocker, shown whole as the footer's reason,
    // with the run's time on the line under it.
    const footer = page.getByRole('paragraph').filter({ hasText: SETUP_REFUSAL });
    await ui(footer).toHaveText(`${SETUP_REFUSAL}${BLOCKED_ESTIMATE}`);
    await ui(footer.getByTestId('report-blocked-estimate')).toHaveText(BLOCKED_ESTIMATE);
    await ui(run).toBeDisabled();
    await testInfo.attach('form-refused', { contentType: 'image/png', body: await page.screenshot() });
  });

  await test.step('backend check 3: runs/ refuses the form\'s run with 503 and the license code, and the page sent none', async () => {
    // insightsScope.js buildRunPayload for this form: the Usage lens's question
    // on traces, at the picked size, over the form's default window.
    const sent = {
      project_id: projectId,
      config: { name: QUESTION, unit: 'traces', lens: 'usage', question: QUESTION, sample_size: PICKED_SAMPLE },
      scope: { preset: '7D', filters: [] },
      sample_size: PICKED_SAMPLE,
    };
    const refused = await actor.api.request<Refusal>('post', RUNS, { data: sent });
    await testInfo.attach('run-refused', { contentType: 'application/json',
      body: JSON.stringify({ sent, status: refused.status, body: refused.body }) });
    expect(refused.status).toBe(503);
    expect(refused.body).toMatchObject({ status: false, code: SETUP_CODE, message: SETUP_REFUSAL });
    expect(starts).toEqual([]);
  });

  await test.step('backend check 4: PG holds no report and no run for the project', async () => {
    const configs = await probe.pg<{ id: string }>(
      `SELECT id::text AS id FROM tracer_insight_config
       WHERE project_id = $1 AND organization_id = $2`,
      [projectId, actor.organizationId]);
    const runs = await probe.pg<{ id: string }>(
      `SELECT id::text AS id FROM tracer_insight_run
       WHERE project_id = $1 AND organization_id = $2`,
      [projectId, actor.organizationId]);
    await testInfo.attach('pg', { contentType: 'application/json', body: JSON.stringify({ configs, runs }) });
    expect(configs).toEqual([]);
    expect(runs).toEqual([]);
  });
});
