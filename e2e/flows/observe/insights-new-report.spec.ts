import { request } from '@playwright/test';
import type { Request, Route } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The licensed customer signs in through the page (lib/licensed-page-sign-in.ts), and its org may
// use Insights (e2e/stack/backend/settings_e2e.py). This install can't run a report at all:
// Insights reads with Future AGI's managed models by default (ee/agenthub/insights/llm.py
// model_for) and the stack sets no EE_LICENSE_KEY, so the run-start preflight (llm.py
// setup_refusal) keeps Run report off and runs/ refuses before saving. This flow proves Sessions is
// counted when picked before the page has finished checking that the project has sessions, and
// that the report is refused with its reason, not started.

// Insights/insightsApi.js useHasSessions → observePopulation.js collectPopulation:
// the New report form asks the Sessions list for one row of the whole project to
// pick its default unit. readQuery (utils/axios.js) sends it as a POST read; body
// captured with page.on('request') from the running app:
// {"project_id":…,"page_number":0,"page_size":1,"filters":"[]"}.
const SESSION_LIST = '/tracer/trace-session/list_sessions/';
// insightsApi.js fetchScopeCount (axios.js insightsEstimate) and startRun
// (axios.js insightsRuns). The page also posts {project_id, action} to the
// estimate for its action credits (useActionCredits); only bodies with a unit
// are population counts (captured with page.on('request') from the running app).
const ESTIMATE = '/tracer/insights/estimate/';
const RUNS = '/tracer/insights/runs/';
// layouts/dashboard/config-navigation.jsx: the OBSERVE section's "Tracing" item, a link in the
// sidebar's nav landmark (as OBS-E2E-064 opens it).
const TRACING = 'Tracing';
// InstantEval/EvaluateMenu.jsx action title on the Traces view.
const FIND_PATTERNS = /Find patterns/;
// NewReport.jsx: the hub's unit group ("Analyse each"), its buttons
// (observePopulation.js UNITS[*].title) and the primary action; ReportRail.jsx:
// the rail's New report.
const UNIT_GROUP = 'Analyse each';
const RUN_REPORT = 'Run report';
const NEW_REPORT = 'New report';
// The preflight's refusal: ee/agenthub/insights/llm.py LICENSE and
// _MANAGED_REFUSALS["NO_ENTERPRISE_LICENSE"]; the estimate carries it as
// setup_problem, NewReport.jsx shows it as the footer's reason, and runs/
// answers 503 with it (tracer/views/insights.py InsightRunCreateView).
const SETUP_CODE = 'license';
const SETUP_REFUSAL = 'Insights couldn\'t use Future AGI\'s managed models: they need an Enterprise '
  + 'license. Add one in Settings → License, or set INSIGHTS_FAST_MODEL and INSIGHTS_THINKING_MODEL '
  + 'to models your own gateway serves.';
// NewReport.jsx blockedEstimate: what the run would take stays in the footer beside the reason
// (its own line, data-testid report-blocked-estimate), as the design's footer keeps its time line.
// Two sessions take insightsFormat.js estimateMinutes' least, 2 minutes; this stack bills nothing.
const BLOCKED_ESTIMATE = 'about 2 minutes · it keeps running if you leave';
// The question the fresh form starts with on the Usage lens (insightsLenses.js).
const QUESTION = 'What are people asking for?';
// The seed: session A has two traces, session B one, so the Sessions count is 2.
const TRACES_PER_SESSION = [2, 1];
// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

type Envelope<T> = { status: boolean; result: T };
type SpanSession = { id: string; project_id: string; session_id: string | null };
type CountResult = { population: number; setup_problem?: { code: string; message: string } | null };
type Refusal = { status: boolean; code: string; message: string };

test.use({ viewport: { width: 1600, height: 1100 } }); // the reports rail fits beside the form at ≥ 1440 (InsightsView.jsx RAIL_FITS_WIDTH)

test('OBS-E2E-063: choose Sessions for a new Insights report while the session check is still loading, and see the report refused on an install that cannot run one', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-063', area: 'observe',
    userGoal: 'Have a new Insights report count Sessions even when I pick Sessions before the page has finished checking that the project has sessions, and, on an install whose Insights models need a license it does not have, see Run report kept off with the reason instead of starting a report that would fail',
    steps: [
      'seed three traces with session.id in two sessions in a minted project',
      'sign in through the sign-in page',
      'open Tracing from the sidebar and click the project\'s row, which opens its Traces view',
      'hold every sessions check from here on (the real request is delayed, then continued; nothing is stubbed)',
      'choose Find patterns in the Traces view\'s Evaluate menu (a New report on Traces, in the hub\'s Insights tab), then the rail\'s New report (a fresh form)',
      'click the already-selected Sessions unit',
      'see the estimate go out for sessions while the check is still held, and Run report kept off with the license reason',
      'release the check: Run report stays off with the same reason',
    ],
    backendChecks: [
      'ClickHouse spans FINAL holds every seeded span with its trace_session_id: one session per label, two in all',
      'POST /tracer/insights/estimate/ was sent with unit sessions before the held sessions check was released, counted the two sessions and carries setup_problem {code license, message the license refusal}',
      'POST /tracer/insights/runs/ with a sessions run body answers 503 with code license and the same message, and the page itself sends none',
      'PG holds no insights config and no run for the project under the actor org',
    ],
    browserChecks: [
      'Find patterns opens /dashboard/insights/:id/reports?new=1 on Traces, says it came from Traces and links back to the Traces view',
      'while the check is held and after it is answered, Run report is disabled and the footer reads the license refusal, with the run\'s time on the line under it',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 + sign-in 2 UI_READY 120 + Tracing and the row 2 UI_READY 120 + seven UI_READY
  // browser waits (menu, form, held check, estimate, reason, check answered, reason) 420 + API, PG
  // and headroom 45.
  test.setTimeout(720_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-obs63-${suffix}`;
  const labels = [`e2e-obs63-a-${suffix}`, `e2e-obs63-b-${suffix}`];
  const seeded: { label: string; spanIds: string[] }[] = [];

  await test.step('seed: three traces in two sessions', async () => {
    const req = await request.newContext();
    try {
      for (const [index, label] of labels.entries()) {
        const spanIds: string[] = [];
        for (let turn = 0; turn < TRACES_PER_SESSION[index]; turn++) {
          const trace = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
            secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
            rootAttributes: { 'session.id': label }, childAttributes: { 'session.id': label, 'fi.span.kind': 'llm' } });
          spanIds.push(...trace.spanIds);
        }
        seeded.push({ label, spanIds });
      }
    } finally {
      await req.dispose();
    }
  });
  const allIds = seeded.flatMap(s => s.spanIds);

  const { projectId, sessionIds } = await test.step('backend check 1: spans carry their trace_session_id', async () => {
    const idsLiteral = allIds.map(id => `'${id}'`).join(','); // harness-generated 16-hex ids, not request input
    let facts: SpanSession[] = [];
    await expect.poll(async () => {
      facts = await probe.ch<SpanSession>(
        `SELECT id, toString(project_id) AS project_id, toString(trace_session_id) AS session_id
         FROM spans FINAL WHERE id IN (${idsLiteral})`);
      return facts.map(row => row.id).sort();
    }, POLL.SPAN_VISIBLE).toEqual([...allIds].sort());
    const projectIds = [...new Set(facts.map(row => row.project_id))];
    expect(projectIds).toHaveLength(1);
    const ids = seeded.map(({ spanIds }) => {
      const sessions = [...new Set(facts.filter(row => spanIds.includes(row.id)).map(row => row.session_id))];
      expect(sessions).toHaveLength(1);
      expect(sessions[0]).toMatch(/^[0-9a-f-]{36}$/);
      return sessions[0] as string;
    });
    expect(new Set(ids).size).toBe(2);
    // Each session id reads back exactly its own spans, project-wide.
    for (const [index, { spanIds }] of seeded.entries()) {
      const rows = await probe.ch<{ id: string }>(
        `SELECT id FROM spans FINAL WHERE project_id = {p:UUID} AND trace_session_id = {s:UUID}`,
        { p: projectIds[0], s: ids[index] });
      expect(rows.map(row => row.id).sort()).toEqual([...spanIds].sort());
    }
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      projectId: projectIds[0], projectName, organizationId: actor.organizationId,
      sessions: seeded.map((s, i) => ({ ...s, sessionId: ids[i] })),
    }) });
    return { projectId: projectIds[0], sessionIds: ids };
  });

  // Ordered log of the sessions check and the estimates, as the browser saw them,
  // and every run start the page sends.
  const events: string[] = [];
  const starts: string[] = [];
  const held: Route[] = [];
  let holding = true; // until release; a check that is sent after it goes through
  let recording = false; // from the New report click: the Insights page counts traces on its own before it
  let sessionsCounted: ReturnType<typeof page.waitForResponse> | undefined;
  const isCheck = (req: Request) => {
    if (req.method() !== 'POST' || new URL(req.url()).pathname !== SESSION_LIST) return false;
    const body = req.postDataJSON() as { project_id?: string; page_size?: number; filters?: string };
    return body.project_id === projectId && body.page_size === 1 && body.filters === '[]';
  };
  const isCount = (req: Request) => req.method() === 'POST' && new URL(req.url()).pathname === ESTIMATE
    && typeof (req.postDataJSON() as { unit?: string }).unit === 'string';
  page.on('request', req => {
    if (recording && isCount(req)) events.push(`estimate:${(req.postDataJSON() as { unit: string }).unit}`);
    if (req.method() === 'POST' && new URL(req.url()).pathname === RUNS) starts.push(req.url());
  });
  page.on('response', res => { if (isCheck(res.request())) events.push('check-answered'); });
  const release = async () => {
    holding = false;
    for (const route of held.splice(0)) {
      events.push('check-released');
      await route.continue();
    }
  };

  try {
    await test.step('UI: sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor);
      // Where sign-in lands (config-global.js PATH_AFTER_LOGIN, under /dashboard/).
      await ui(page).toHaveURL(/\/dashboard\//);
    }, { timeout: 2 * UI_READY });

    await test.step('UI: the sidebar\'s Tracing and the project\'s row open its Traces view', async () => {
      await page.getByRole('navigation').getByRole('link', { name: TRACING, exact: true }).click();
      await ui(page).toHaveURL(/\/dashboard\/observe\/?(\?|$)/);
      // sections/project/ObserveListView.jsx: the row's name cell; a row click opens its llm-tracing
      // page, on the Traces view. The tags cell names the project only in an aria-label.
      await page.getByRole('row').filter({ hasText: projectName })
        .getByText(projectName, { exact: true }).click();
      await ui(page).toHaveURL(new RegExp(`/dashboard/observe/${projectId}/llm-tracing`));
    }, { timeout: 2 * UI_READY });

    await test.step('UI: Find patterns opens the hub\'s Insights tab on Traces, and the rail\'s New report opens a fresh form', async () => {
      await page.getByRole('button', { name: 'Evaluate', exact: true }).click();
      // Hold the check from here on; only the one-row whole-project check is held. The form that Find
      // patterns opens sends it too, and an answer to that one is an answer for the fresh form as well
      // (insightsApi.js useHasSessions: one query per project, fresh for five minutes).
      // journey: delays the app's own sessions check and then continues it unchanged (no answer is faked), so the click can land while it is still loading
      await page.route(`**${SESSION_LIST}**`, route => {
        if (!holding || !isCheck(route.request())) return route.continue();
        held.push(route);
      });
      // From the Traces view, Find patterns hands the view over: a New report
      // on Traces, already chosen (LLMTracingView.jsx openInsights), which
      // counts traces at once. Let that count land before recording.
      const tracesCounted = page.waitForResponse(res => isCount(res.request())
        && (res.request().postDataJSON() as { unit: string }).unit === 'traces', { timeout: UI_READY });
      await page.getByRole('menu').getByRole('menuitem').filter({ hasText: FIND_PATTERNS }).click();
      // With the Insights hub on (the E2E frontend's build), the hub is the
      // only home of reports: observeHandoff.js insightsReportLink.
      await ui(page).toHaveURL(new RegExp(`/dashboard/insights/${projectId}/reports\\?(.*&)?new=1`));
      await ui(page.getByRole('group', { name: UNIT_GROUP }).getByRole('button', { name: 'Traces', exact: true }))
        .toHaveAttribute('aria-pressed', 'true');
      // The hand-off says where it came from, with a link back to that view.
      await ui(page.getByText('From Traces', { exact: true })).toBeVisible();
      await ui(page.getByRole('link', { name: 'Back to Traces', exact: true }))
        .toHaveAttribute('href', new RegExp(`^/dashboard/observe/${projectId}/llm-tracing\\?`));
      await tracesCounted;
      recording = true;
      // NewReport.jsx unitSettling: Sessions, the default, is counted at once, beside the
      // check rather than after it, so the count is awaited from the click on.
      sessionsCounted = page.waitForResponse(res => isCount(res.request())
        && (res.request().postDataJSON() as { unit: string }).unit === 'sessions', { timeout: UI_READY });
      // The rail's New report starts a fresh form whose unit nobody has chosen.
      await page.getByRole('navigation', { name: 'Reports' }).getByRole('button', { name: NEW_REPORT, exact: true }).click();
      // InsightsView.jsx: ?new=1 with no seed is a form with nothing handed over.
      await ui(page).toHaveURL(new RegExp(`^(?!.*[?&]seed=).*/dashboard/insights/${projectId}/reports\\?(.*&)?new=1(&|$)`));
      await ui(page.getByRole('heading', { name: NEW_REPORT, exact: true })).toBeVisible();
    });

    const group = page.getByRole('group', { name: UNIT_GROUP });
    const sessions = group.getByRole('button', { name: 'Sessions', exact: true });
    const run = page.getByRole('button', { name: RUN_REPORT, exact: true });
    // NewReport.jsx: the setup refusal is the first blocker, shown whole as the footer's reason,
    // with the run's time on the line under it.
    const reason = page.getByRole('paragraph').filter({ hasText: SETUP_REFUSAL });
    const reasonText = `${SETUP_REFUSAL}${BLOCKED_ESTIMATE}`;
    const estimateLine = reason.getByTestId('report-blocked-estimate');

    const estimate = await test.step('UI: the fresh form counts its default Sessions unit at once, while the check is held', async () => {
      if (!sessionsCounted) throw new Error('the sessions count was not awaited from the New report click');
      const response = await sessionsCounted;
      expect(response.ok()).toBe(true);
      // The count is answered and the check is still held: nothing answered or released.
      expect(events).toEqual(['estimate:sessions']);
      await ui(sessions).toHaveAttribute('aria-pressed', 'true');
      await ui(reason).toHaveText(reasonText);
      await ui(estimateLine).toHaveText(BLOCKED_ESTIMATE);
      await ui(run).toBeDisabled();
      await testInfo.attach('form-while-held', { contentType: 'image/png', body: await page.screenshot() });
      return response;
    });

    await test.step('backend check 2: the estimate went out for sessions before the check was released, with the setup refusal', async () => {
      expect(events).toEqual(['estimate:sessions']);
      // One of the first form too, when the app gave it up for the fresh form's.
      expect(held.length).toBeGreaterThan(0);
      expect(estimate.request().postDataJSON()).toMatchObject({ project_id: projectId, unit: 'sessions' });
      const body = await estimate.json() as Envelope<CountResult>;
      await testInfo.attach('estimate', { contentType: 'application/json', body: JSON.stringify(body) });
      expect(body.result.population).toBe(sessionIds.length);
      expect(body.result.setup_problem).toEqual({ code: SETUP_CODE, message: SETUP_REFUSAL });
    });

    await test.step('UI: once the check is answered, Run report stays off with the same reason', async () => {
      await release();
      await ui.poll(() => events.includes('check-answered')).toBe(true);
      await ui(reason).toHaveText(reasonText);
      await ui(estimateLine).toHaveText(BLOCKED_ESTIMATE);
      await ui(run).toBeDisabled();
    });

    await test.step('backend check 3: runs/ refuses a sessions run with 503 and the license code, and the page sent none', async () => {
      // insightsScope.js buildRunPayload for this form: the Usage lens's
      // question on sessions, at the default sample, over the default window.
      const sent = {
        project_id: projectId,
        config: { name: QUESTION, unit: 'sessions', lens: 'usage', question: QUESTION, sample_size: 300 },
        scope: { preset: '7D', filters: [] },
        sample_size: 300,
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
  } finally {
    await release(); // nothing is left held, whichever step failed
  }
});
