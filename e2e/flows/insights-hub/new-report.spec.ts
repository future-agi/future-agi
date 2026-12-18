import { request } from '@playwright/test';
import type { Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The licensed customer signs in through the page (lib/licensed-page-sign-in.ts): the browser starts
// signed out, and the actor's org may use Insights (e2e/stack/backend/settings_e2e.py), so the hub's
// Reports tab mounts the report pages instead of the upgrade page INSIGHTSHUB-E2E-001 pins. A run's
// prepare stage needs a managed model token the stack doesn't have, so every run ends failed there:
// this flow proves the report is started with the sample size picked in the hub's form, not what the
// report says.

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
const REPORTS_TAB = 'Reports';
// insightsApi.js fetchScopeCount (axios.js insightsEstimate) and startRun
// (axios.js insightsRuns); tracer/views/insights.py answers runs/ with
// {run_id, config_id}. Only estimate bodies with a unit are population counts;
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
// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

type Envelope<T> = { status: boolean; result: T };
type SpanProject = { id: string; project_id: string };
type ConfigRow = { id: string; unit: string; sample_size: number };
type RunRow = { id: string; config_id: string; unit: string; status: string; sample_size: number };
type CountBody = { project_id?: string; unit?: string; sample_size?: number };

test.use({ viewport: { width: 1600, height: 1100 } }); // the reports rail shows expanded at ≥ 1440 (InsightsView.jsx RAIL_FITS_WIDTH)

test('INSIGHTSHUB-E2E-020: start a new report from the Insights hub with a picked sample size', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-020', area: 'insights-hub',
    userGoal: 'Open a project\'s Reports tab in the Insights hub, start a New report on Traces, pick a sample size other than the default and run it, so the report reads that many (the report is started, its contents are not claimed: a run cannot finish in the E2E stack)',
    steps: [
      'seed two traces in a minted project through the collector',
      'sign in through the sign-in page',
      'open Insights from the sidebar',
      'pick the project on the hub\'s pick page',
      'choose Reports in the hub\'s tab row',
      'choose New report in the reports rail',
      'choose Traces under "Analyse each"',
      'open the sample picker and choose 50',
      'click Run report once the count for that size is in',
    ],
    backendChecks: [
      'ClickHouse spans FINAL holds every seeded span under one project',
      'POST /tracer/insights/estimate/ is re-sent for traces with sample_size 50 after the pick, and counts the two seeded traces',
      'POST /tracer/insights/runs/ is sent with sample_size 50 on the run and its config, and returns a run_id and config_id',
      'PG holds exactly one insights config for the project (unit traces, sample_size 50) and one run for it, under the actor org',
    ],
    browserChecks: [
      'the hub\'s Reports tab opens the report pages, not the upgrade page',
      'New report opens /dashboard/insights/:id/reports?new=1 with the New report form',
      'Run report waits for the count at the picked size, then the hub opens the started run',
      'the sidebar\'s Insights links to /dashboard/insights and, with no remembered project, opens the hub\'s "Pick a project" page',
      'picking the project opens the hub at /dashboard/insights/:id/, and after Reports in the tab row the page is /dashboard/insights/:id/reports',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 s + nine UI_READY browser waits 540 s (sign-in counted twice: the helper's own
  // wait and the dashboard URL; sidebar to the pick page; the pick; Reports in the tab row and the
  // rail; form; re-count; Run enabled; run start) + seeding, navigation and PG headroom 45 s = 600 s.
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

  // Every population count the form sends, as the browser sent it.
  const counts: CountBody[] = [];
  const isCount = (req: Request) => req.method() === 'POST' && new URL(req.url()).pathname === ESTIMATE
    && typeof (req.postDataJSON() as CountBody).unit === 'string';
  page.on('request', req => { if (isCount(req)) counts.push(req.postDataJSON() as CountBody); });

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

  await test.step('UI: Reports in the tab row shows the reports rail, and the rail\'s New report opens the form', async () => {
    // Where the pick already opened Reports, this click changes nothing (insights-hub/HubFrame.jsx
    // handleTab returns on the open tab); where it opened another tab, it opens Reports.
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
    await ui(run).toBeEnabled();
    await testInfo.attach('form-picked', { contentType: 'image/png', body: await page.screenshot() });
    return response;
  });

  await test.step('backend check 2: the count went out again for traces at the picked size', async () => {
    expect(recount.request().postDataJSON()).toMatchObject({ project_id: projectId, unit: 'traces', sample_size: PICKED_SAMPLE });
    const body = await recount.json() as Envelope<{ population: number }>;
    await testInfo.attach('counts', { contentType: 'application/json', body: JSON.stringify({ counts, estimate: body }) });
    // The traces grid's count (instant_eval_rows.py count_population →
    // trace_list.py build_count_query) reads spans or trace_count_rollup, which
    // a materialized view fills from spans: visible with the spans above.
    expect(body.result.population).toBe(TRACES);
    // The last count before Run is the picked size, not the form's default.
    const traceCounts = counts.filter(c => c.project_id === projectId && c.unit === 'traces');
    expect(traceCounts[traceCounts.length - 1]?.sample_size).toBe(PICKED_SAMPLE);
  });

  const started = await test.step('UI + API: Run report starts the run with the picked size', async () => {
    const response = page.waitForResponse(res => res.request().method() === 'POST'
      && new URL(res.url()).pathname === RUNS, { timeout: UI_READY });
    await run.click();
    const runs = await response;
    const body = await runs.json() as Envelope<{ run_id: string; config_id: string }>;
    await testInfo.attach('run', { contentType: 'application/json',
      body: JSON.stringify({ status: runs.status(), sent: runs.request().postDataJSON(), body }) });
    expect(runs.status()).toBe(200);
    // insightsScope.js buildRunPayload: the size rides on the run and its config.
    expect(runs.request().postDataJSON()).toMatchObject({ project_id: projectId, sample_size: PICKED_SAMPLE,
      config: { unit: 'traces', sample_size: PICKED_SAMPLE } });
    expect(body.result.run_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(body.result.config_id).toMatch(/^[0-9a-f-]{36}$/);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/reports\\?(.*&)?report=${body.result.config_id}&run=${body.result.run_id}`));
    return body.result;
  });

  await test.step('backend check 3: PG holds one traces report of 50 and its run for the actor org', async () => {
    const configs = await probe.pg<ConfigRow>(
      `SELECT id::text AS id, unit, sample_size FROM tracer_insight_config
       WHERE project_id = $1 AND organization_id = $2 AND deleted = false`,
      [projectId, actor.organizationId]);
    const runs = await probe.pg<RunRow>(
      `SELECT id::text AS id, config_id::text AS config_id, unit, status, sample_size FROM tracer_insight_run
       WHERE project_id = $1 AND organization_id = $2 AND deleted = false`,
      [projectId, actor.organizationId]);
    await testInfo.attach('pg', { contentType: 'application/json', body: JSON.stringify({ configs, runs }) });
    expect(configs).toEqual([{ id: started.config_id, unit: 'traces', sample_size: PICKED_SAMPLE }]);
    expect(runs.map(row => ({ id: row.id, config_id: row.config_id, unit: row.unit })))
      .toEqual([{ id: started.run_id, config_id: started.config_id, unit: 'traces' }]);
  });
});
