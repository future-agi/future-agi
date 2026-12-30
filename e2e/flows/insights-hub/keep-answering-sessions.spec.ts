import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import type { TestActor } from '../../lib/provisioning';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The E2E frontend runs with VITE_INSIGHTS_HUB=on (e2e-ci.yml job env, written into
// config.js at container start), and the licensed customer's org may use Instant
// eval, so the hub's Ask tab mounts the Ask page itself. A session question keeps
// answering only there.
// The browser starts signed out (lib/licensed-page-sign-in.ts): the actor signs in through the
// sign-in page, and its e2e-licensed- email is what lets the test image allow Instant eval for
// its org.

// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });
// tracer/views/eval_task.py: pause_eval_task stops a running task's workflow
// (it refuses any other status); mark_eval_tasks_deleted removes a task that
// is not running.
const PAUSE_TASK = '/tracer/eval-task/pause_eval_task/';
const DELETE_TASKS = '/tracer/eval-task/mark_eval_tasks_deleted/';

// The live task this flow saves keeps answering every new session until it
// is stopped; left behind, each run of the flow adds one more to the stack. A
// running task is paused first; one still pending is deleted at once.
let liveTask: string | undefined;
test.afterEach(async ({ actor }) => {
  if (!liveTask) return;
  const id = liveTask;
  liveTask = undefined;
  await actor.api.post(`${PAUSE_TASK}?eval_task_id=${encodeURIComponent(id)}`).catch(() => undefined);
  await actor.api.post(DELETE_TASKS, { eval_task_ids: [id] });
});

// useInstantEval.js startAskRun and page/useAskRun.js (tracer/views/instant_eval_scale.py).
const START = '/tracer/instant-eval/start/';
const SUMMARY = '/tracer/instant-eval/summary/';
// src/utils/axios.js endpoints.project.createEvalTask / getEvalTaskList.
const CREATE_TASK = '/tracer/eval-task/';
const LIST_TASKS = '/tracer/eval-task/list_eval_tasks/';
// useInstantEval.js LIVE_TASK_PREFIX: every live task Keep answering saves is named so.
const LIVE_TASK_PREFIX = 'Instant eval (live)';
// src/utils/axios.js endpoints.develop.apiKey.status / .create.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// The body AI Providers posts for a first TypeSafe key, as OBS-E2E-065 sends it;
// e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
// InstantEval/EvaluateMenu.jsx action title.
const ASK_A_QUESTION = /Ask a question/;
// results/KeepAnswering.jsx: Observe's button. In the hub Keep answering is in
// the run's ⋯ (page/AskOriginParts.jsx HubRunMenu, as the design has it): its
// item, its confirm dialog, the toast it saves with, and the item once live.
const KEEP_ANSWERING = 'Keep answering new sessions';
const MORE_ACTIONS = 'More actions';
const KEEP_ITEM = 'Keep answering';
const KEEP_DIALOG = 'Keep answering new sessions?';
const STOP_ITEM = 'Stop answering new sessions';
const ANSWERED_ONCE = /Each session is answered once; later turns don't change its answer\./;
const SAVED = /^Keeps answering every new session\. Saved as the eval /;
// page/AskRunView.jsx: sits in the same action row as Keep answering once a run is done.
const RUN_AGAIN = 'Run again';
// layouts/dashboard/config-navigation.jsx: the OBSERVE section's "Tracing" item (path
// paths.dashboard.observe), a link in the sidebar's nav landmark (nav-section-vertical.jsx).
const TRACING = 'Tracing';
// components/observe-tabs/ObserveTabBar.jsx: the project tab bar's fixed tabs (data-fixed-section)
// and its fixed Sessions tab; FixedTab.jsx names an allowed tab by its label alone. Scoped to the
// fixed tabs rather than the whole bar, which also holds the toolbar slot the view's own buttons
// portal into.
const FIXED_TABS = '[data-fixed-section]';
const SESSIONS_TAB = 'Sessions';
// routes/paths.js insightsHub.root and .tab.
const HUB = '/dashboard/insights';
// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path
// insightsHub.root). Locator as flows/insights-hub/hub.spec.ts openHubFromNav.
const NAV_ITEM = /^Insights/;
// insights-hub/HubFrame.jsx ProjectPicker: a select named "Project", showing the open project's
// name as its value.
const PICKER = 'Project';
// insights-hub/HubFrame.jsx: the tab row (role="navigation", aria-label "Insights tabs") and the
// Ask tab's label; FixedTab.jsx names an allowed tab by its label alone.
const TAB_ROW = 'Insights tabs';
const ASK_TAB = 'Ask';
// page/AskComposer.jsx: with the hub on, Ask a question opens the hub's composer, whose button
// reads Ask; what it reads and costs is its tooltip.
const ASK = 'Ask';

// Two sessions: one of two traces, one of a single trace.
const SEED = [
  { key: 'a1', session: 'a' },
  { key: 'a2', session: 'a' },
  { key: 'b1', session: 'b' },
] as const;
// A third session, sent only after the live task is saved. The live task reads
// new sessions every 30 s (poll_interval_seconds, tfc/temporal/eval_tasks/types.py),
// inside the EVAL_RESULT budget.
const LATER = { key: 'c1', session: 'c' } as const;
const SESSIONS = new Set(SEED.map(({ session }) => session)).size;
const DONE_LINE = new RegExp(`^${SESSIONS} sessions answered( in .+)?$`);

interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }
interface Summary { result: { status: string; total: number; answered: number; failed: number } }
interface LiveTask { id: string; name: string; status: string; run_type: string; row_type: string;
  evals_applied: string[]; filters_applied: { filters?: unknown[] } | null }
interface TaskList { result: { table: LiveTask[] } }

/** Saves the org's TypeSafe key the way AI Providers does, unless a flow
 * earlier in this worker already saved it (the licensed actor is shared). */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

test('INSIGHTSHUB-E2E-011: keep answering a session question in the Insights hub, once', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-011', area: 'insights-hub',
    userGoal: 'Ask Jev a question about my sessions, then from the Insights hub keep answering it for every new session, without saving the same live task twice, and see a later session answered',
    steps: [
      'send 3 traces in 2 sessions to a new Observe project',
      'save the org TypeSafe key through the endpoint AI Providers uses',
      'sign in through the sign-in page',
      'open Tracing from the sidebar, click the project\'s row, open its Sessions tab and its Evaluate menu, and choose Ask a question, which opens Ask in the Insights hub',
      'type a question and click Ask',
      'watch the run finish on the hub\'s run page',
      'open Insights from the sidebar, which reopens the project, and open its Ask tab, which opens the newest run: the one just asked',
      'open the run\'s More actions, click Keep answering, read the confirm, and click Keep answering',
      'reload the run and open its More actions again',
      'wait for the live task to run and finish its first pass',
      'send 1 trace in a third session to the project',
    ],
    backendChecks: [
      'TrajectDB curated_trace_sessions holds exactly the 2 seeded sessions for the project',
      'POST /tracer/instant-eval/start/ is sent with unit sessions and reaches status completed with every session answered',
      'POST /tracer/eval-task/ is sent once, with run_type continuous, row_type sessions and the run\'s evaluator, and answers 200',
      'GET /tracer/eval-task/list_eval_tasks/ lists exactly one live sessions task for the project, before and after the second click',
      'PG tracer_eval_task shows the live task running with its continuous cursor set before the third session is sent',
      'PG tracer_eval_logger holds one completed, error-free answer with a value from the live task for the third session, by the run\'s evaluator',
    ],
    browserChecks: [
      'Ask a question opens /dashboard/insights/:id/ask; the run opens there done, with Run again and no Keep answering button',
      'the sidebar\'s Insights reopens the project, and its Ask tab opens the run with Run again and the run\'s More actions, whose Keep answering confirm says each session is answered once',
      'Keep answering says where the eval is saved; after the reload, More actions offers Stop answering new sessions instead, and nothing more is posted',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 3 SPAN_VISIBLE 45 + 3 EVAL_RESULT 270 + sign-in 2 UI_READY 120 + six navigation steps 360
  // + eight UI_READY browser waits 480 + headroom 30 = 1,305 s.
  test.setTimeout(1_305_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-hub11-${suffix}`;
  const question = `Did the user get help in e2e-hub11-${suffix}?`;
  const sessionOf = (session: string) => `e2e-hub11-${suffix}-session-${session}`;
  const creates: string[] = [];
  page.on('request', req => {
    if (new URL(req.url()).pathname === CREATE_TASK && req.method() === 'POST') creates.push(req.url());
  });
  // Keep answering's confirm in the hub: a dialog named for what it starts.
  const confirm = () => page.getByRole('dialog', { name: KEEP_DIALOG, exact: true });
  const liveSessionTasks = async (projectId: string) => (await actor.api.get<TaskList>(LIST_TASKS,
    { project_id: projectId, name: LIVE_TASK_PREFIX, page_number: 0, page_size: 50 }))
    .result.table.filter(task => task.run_type === 'continuous' && task.row_type === 'sessions');

  const { projectId } = await test.step('seed: 3 traces in 2 sessions', async () => {
    const req = await request.newContext();
    const traceIds: string[] = [];
    try {
      for (const { key, session } of SEED) {
        const attrs = { 'session.id': sessionOf(session) };
        const seeded = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
          rootAttributes: { ...attrs, 'input.value': `e2e-hub11-${suffix}-${key}`,
            'output.value': `plain reply ${suffix}` },
          childAttributes: attrs });
        traceIds.push(seeded.traceId);
      }
    } finally {
      await req.dispose();
    }
    let rows: { project_id: string; traces: string }[] = [];
    await expect.poll(async () => {
      rows = await probe.tdb<{ project_id: string; traces: string }>(
        `SELECT toString(project_id) AS project_id, toString(uniqExact(trace_id)) AS traces FROM spans FINAL
          WHERE trace_id IN (SELECT arrayJoin(JSONExtract({ids:String}, 'Array(String)'))) GROUP BY project_id`,
        { ids: JSON.stringify(traceIds) });
      return rows.map(row => Number(row.traces));
    }, POLL.SPAN_VISIBLE).toEqual([SEED.length]);
    const projectId = rows[0].project_id;
    await expect.poll(async () => (await probe.tdb<{ external_session_id: string }>(
      `SELECT external_session_id FROM curated_trace_sessions FINAL
        WHERE project_id = {p:UUID} AND is_deleted = 0 ORDER BY external_session_id`,
      { p: projectId })).map(row => row.external_session_id), POLL.SPAN_VISIBLE)
      .toEqual([...new Set(SEED.map(({ session }) => sessionOf(session)))].sort());
    await testInfo.attach('seeded', { contentType: 'application/json',
      body: JSON.stringify({ projectId, projectName, traceIds, organizationId: actor.organizationId }) });
    return { projectId };
  });

  await test.step('seed: the org TypeSafe key', () => ensureTypesafeKey(actor));

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands (config-global.js PATH_AFTER_LOGIN, under /dashboard/).
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the sidebar\'s Tracing opens the project list', async () => {
    await page.getByRole('navigation').getByRole('link', { name: TRACING, exact: true }).click();
    await ui(page).toHaveURL(/\/dashboard\/observe\/?(\?|$)/);
  }, { timeout: UI_READY });

  await test.step('UI: the project\'s row opens the project', async () => {
    // sections/project/ObserveListView.jsx: the row's name cell; a row click opens its llm-tracing
    // page. The tags cell names the project only in an aria-label, so the text match is single.
    await page.getByRole('row').filter({ hasText: projectName })
      .getByText(projectName, { exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`/dashboard/observe/${projectId}/llm-tracing`));
  }, { timeout: UI_READY });

  await test.step('UI: the tab bar\'s Sessions opens the project\'s sessions', async () => {
    await page.locator(FIXED_TABS).getByRole('tab', { name: SESSIONS_TAB, exact: true }).click();
    // sections/projects/ObservePage.jsx handleTabChange: sessions?tab=sessions.
    await ui(page).toHaveURL(new RegExp(`/dashboard/observe/${projectId}/sessions\\?(.*&)?tab=sessions(&|$)`));
  }, { timeout: UI_READY });

  const { taskId, configId } = await test.step('UI: ask the question about the 2 sessions', async () => {
    await page.getByRole('button', { name: 'Evaluate', exact: true }).click();
    await page.getByRole('menu').getByRole('menuitem').filter({ hasText: ASK_A_QUESTION }).click();
    // With the hub on, the hub is the only home of Ask (observeHandoff.js askLink).
    await ui(page).toHaveURL(url => url.pathname === `${HUB}/${projectId}/ask`);
    await page.getByRole('textbox', { name: 'Question 1' }).fill(question);
    const ask = page.getByTestId('ask-actions').getByRole('button', { name: ASK, exact: true });
    await ui(ask).toBeEnabled();
    const started = page.waitForResponse(r => new URL(r.url()).pathname === START
      && r.request().method() === 'POST', { timeout: UI_READY });
    await ask.click();
    const response = await started;
    const sent = response.request().postDataJSON() as { config_ids: string[] };
    const body = await response.json() as { result: { task_id: string } };
    await testInfo.attach('start', { contentType: 'application/json',
      body: JSON.stringify({ request: sent, status: response.status(), body }) });
    expect(response.status()).toBe(200);
    expect(sent).toMatchObject({ project_id: projectId, unit: 'sessions' });
    expect(sent.config_ids).toHaveLength(1);
    return { taskId: body.result.task_id, configId: sent.config_ids[0] };
  });

  await test.step('API: the run completes with every session answered', async () => {
    let summary: Summary['result'] | undefined;
    await expect.poll(async () => {
      summary = (await actor.api.get<Summary>(SUMMARY,
        { project_id: projectId, eval_task_id: taskId, tz: 'UTC' })).result;
      return summary.status;
    }, POLL.EVAL_RESULT).toBe('completed');
    await testInfo.attach('summary', { contentType: 'application/json',
      body: JSON.stringify({ ...summary, timeline: undefined }) });
    expect(summary).toMatchObject({ total: SESSIONS, answered: SESSIONS, failed: 0 });
  });

  await test.step('UI: the hub\'s run page shows the run done, with no Keep answering button', async () => {
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/ask\\?(.*&)?run=${taskId}(&|$)`));
    await ui(page.getByText(DONE_LINE)).toBeVisible();
    await ui(page.getByRole('button', { name: RUN_AGAIN, exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: KEEP_ANSWERING })).toHaveCount(0);
  });

  await test.step('UI: the sidebar\'s Insights reopens the project in the hub', async () => {
    await page.getByRole('navigation').getByRole('link', { name: NAV_ITEM }).click();
    // The hub remembers the project it last opened (insights-hub/hubContext.js), this one, so the
    // nav item reopens it on its default tab: Insights here, Topics where that tab is on.
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/`));
    await ui(page.getByRole('combobox', { name: PICKER, exact: true })).toHaveValue(projectName);
  }, { timeout: UI_READY });

  await test.step('UI: the tab row\'s Ask opens the project\'s Ask tab', async () => {
    await page.getByRole('navigation', { name: TAB_ROW, exact: true })
      .getByRole('button', { name: ASK_TAB, exact: true }).click();
    // With no run in the URL, AskPage.jsx opens the project's newest run, the one just asked:
    // the next step reads run=<task id>.
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/ask(\\?|$)`));
  }, { timeout: UI_READY });

  const liveTaskId = await test.step('UI + API: in the hub, Keep answering saves one live sessions task', async () => {
    await ui(page.getByText(DONE_LINE)).toBeVisible();
    await ui(page).toHaveURL(new RegExp(`/dashboard/insights/${projectId}/ask\\?(.*&)?run=${taskId}(&|$)`));
    await ui(page.getByRole('button', { name: RUN_AGAIN, exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: KEEP_ANSWERING })).toHaveCount(0);
    await page.getByRole('button', { name: MORE_ACTIONS, exact: true }).click();
    await page.getByRole('menuitem', { name: KEEP_ITEM, exact: true }).click();
    await ui(confirm().getByText(ANSWERED_ONCE)).toBeVisible();
    const created = page.waitForResponse(r => new URL(r.url()).pathname === CREATE_TASK
      && r.request().method() === 'POST', { timeout: UI_READY });
    await confirm().getByRole('button', { name: KEEP_ITEM, exact: true }).click();
    const response = await created;
    const sent = response.request().postDataJSON() as Record<string, unknown>;
    await testInfo.attach('create', { contentType: 'application/json',
      body: JSON.stringify({ request: sent, status: response.status() }) });
    expect(response.status()).toBe(200);
    expect(sent).toMatchObject({ project: projectId, evals: [configId],
      run_type: 'continuous', row_type: 'sessions' });
    await ui(page.getByText(SAVED)).toBeVisible();
    const tasks = await liveSessionTasks(projectId);
    await testInfo.attach('live-tasks', { contentType: 'application/json', body: JSON.stringify(tasks) });
    expect(tasks).toHaveLength(1);
    liveTask = tasks[0].id;
    expect(tasks[0]).toMatchObject({ run_type: 'continuous', row_type: 'sessions' });
    expect(tasks[0].evals_applied).toHaveLength(1);
    return tasks[0].id;
  });

  await test.step('UI + API: asking again finds the saved task and saves none', async () => {
    // A hard load of the hub's run URL: it still names the run after the reload.
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(page.getByRole('button', { name: RUN_AGAIN, exact: true })).toBeVisible();
    await ui(page).toHaveURL(new RegExp(`/dashboard/insights/${projectId}/ask\\?(.*&)?run=${taskId}(&|$)`));
    await page.getByRole('button', { name: MORE_ACTIONS, exact: true }).click();
    // The saved task is found answering, so the ⋯ offers to stop it: there is
    // nothing to save and so no confirm to accept (AskRunView.jsx liveTask).
    await ui(page.getByRole('menuitem', { name: STOP_ITEM, exact: true })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: KEEP_ITEM, exact: true })).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(confirm()).toHaveCount(0);
    expect(creates).toHaveLength(1);
    const tasks = await liveSessionTasks(projectId);
    expect(tasks).toHaveLength(1);
    await testInfo.attach('hub', { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
  });

  await test.step('API: the live task runs and finishes its first pass', async () => {
    // The third session is sent only after this, so the first pass can't
    // answer it: only a later pass of the running task can.
    type TaskRow = { status: string; cursored: boolean };
    let row: TaskRow | undefined;
    await expect.poll(async () => {
      [row] = await probe.pg<TaskRow>(
        `SELECT status, continuous_cursor IS NOT NULL AS cursored FROM tracer_eval_task
          WHERE id = $1 AND deleted = false`, [liveTaskId]);
      return row;
    }, POLL.EVAL_RESULT).toEqual({ status: 'running', cursored: true });
    await testInfo.attach('live-task', { contentType: 'application/json', body: JSON.stringify(row) });
  });

  // The third session is sent by the customer's instrumented app through the collector, a separate
  // sender, not the signed-in user: no page writes a trace. It goes after the last browser action,
  // and no browser step follows.
  await test.step('seed + API: the live task answers a session that starts after it was saved', async () => {
    const req = await request.newContext();
    try {
      const attrs = { 'session.id': sessionOf(LATER.session) };
      await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
        secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
        rootAttributes: { ...attrs, 'input.value': `e2e-hub11-${suffix}-${LATER.key}`,
          'output.value': `plain reply ${suffix}` },
        childAttributes: attrs });
    } finally {
      await req.dispose();
    }
    let sessionId = '';
    await expect.poll(async () => {
      const rows = await probe.tdb<{ trace_session_id: string }>(
        `SELECT trace_session_id FROM curated_trace_sessions FINAL
          WHERE project_id = {p:UUID} AND external_session_id = {s:String} AND is_deleted = 0`,
        { p: projectId, s: sessionOf(LATER.session) });
      sessionId = rows[0]?.trace_session_id ?? '';
      return rows.length;
    }, POLL.SPAN_VISIBLE).toBe(1);
    type Answer = { trace_session_id: string; custom_eval_config_id: string; status: string;
      error: boolean; answered: boolean };
    let answers: Answer[] = [];
    await expect.poll(async () => {
      // `answered`: the row holds a value in one of the answer columns.
      answers = (await probe.pg<Answer>(
        `SELECT trace_session_id::text AS trace_session_id, custom_eval_config_id::text AS custom_eval_config_id,
          status, error,
          (output_bool IS NOT NULL OR output_float IS NOT NULL OR NULLIF(output_str, '') IS NOT NULL
            OR COALESCE(output_str_list, '[]'::jsonb) <> '[]'::jsonb) AS answered
          FROM tracer_eval_logger WHERE eval_task_id = $1 AND deleted = false
          ORDER BY trace_session_id::text`, [liveTaskId]))
        .filter(row => row.trace_session_id === sessionId);
      return answers.map(row => row.status);
    }, POLL.EVAL_RESULT).toEqual(['completed']);
    await testInfo.attach('live-answer', { contentType: 'application/json',
      body: JSON.stringify({ liveTaskId, sessionId, answers }) });
    expect(answers).toEqual([{ trace_session_id: sessionId, custom_eval_config_id: configId, status: 'completed',
      error: false, answered: true }]);
  });
});
