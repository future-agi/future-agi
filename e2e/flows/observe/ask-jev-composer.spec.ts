import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import type { TestActor } from '../../lib/provisioning';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { topicsLive } from '../../lib/topics-live';

// The E2E frontend runs with VITE_INSIGHTS_HUB=on, so Ask a question on a project's Traces view
// opens Ask in the Insights hub (observeHandoff.js askLink), its only home. The browser starts
// signed out (lib/licensed-page-sign-in.ts): the actor signs in through the sign-in page, and its
// e2e-licensed- email is what lets the test image allow Instant eval for its org.

// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

// INSTANT_EVAL_CONFIRM_ROWS=3 on the test backend (e2e/stack/docker-compose.e2e.yml):
// four traces is one past the confirm size, so Ask restates the read first.
const TRACES = 4;
const CONFIRM_ROWS = 3;
// useInstantEval.js estimateAsk / startAskRun (tracer/views/instant_eval_scale.py).
const ESTIMATE = '/tracer/instant-eval/estimate/';
const START = '/tracer/instant-eval/start/';
// src/utils/axios.js endpoints.develop.apiKey.status / .create.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// The body AIProviders.jsx (KeyCard.jsx handleFormSubmit) posts for a first
// TypeSafe key, captured with page.on('request') from the running app:
// {"provider":"typesafe","key":"e2e-decision-typesafe-key","has_key":false}.
// e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
// layouts/dashboard/config-navigation.jsx: the OBSERVE section's "Tracing" item, a link in the
// sidebar's nav landmark (as INSIGHTSHUB-E2E-011 opens it).
const TRACING = 'Tracing';
// InstantEval/EvaluateMenu.jsx action title on the Traces view.
const ASK_A_QUESTION = /Ask a question/;
// page/AskComposer.jsx: the hub composer's button reads Ask (what it reads and costs is its
// tooltip); Add another question adds a numbered box, up to five.
const ASK = 'Ask';
const ADD_QUESTION = 'Add another question';
// page/AskComposer.jsx ConfirmDrawer: past the confirm size the hub restates the read in a side
// drawer, titled with every row it reads, whose one contained primary starts it. It calls them
// traces unless the server knows the project's kind, which it learns only where live Topics is on
// (tracer/services/project_kind.py): traces with no sessions then make an agent project, whose
// units the hub calls runs (insights-hub/insightsHubLinks.js projectUnitWord,
// InstantEval/instantEvalUnits.js hubUnitMeta). lib/topics-live.ts says which stack runs it.
const drawerTitle = (live: boolean) => `Read all ${TRACES} ${live ? 'runs' : 'traces'}?`;
const READ_ALL = `Read all ${TRACES}`;
// Two more questions, typed into the boxes Add another question adds.
const MORE_QUESTIONS = [
  'Is the customer frustrated or upset?',
  'Did the agent promise a refund without checking the order first?',
];

interface Estimate { result: { population: number; rows_to_read: number; needs_confirm: boolean; confirm_rows: number } }
interface Started { result: { task_id: string; rows_requested: number; population: number } }
interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }

/** Saves the org's TypeSafe key the way AI Providers does, unless a flow
 * earlier in this worker already saved it (the licensed actor is shared). */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

test('OBS-E2E-064: Ask about a project\'s traces from Traces with three questions, and the confirm drawer has one primary action', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-064', area: 'observe',
    userGoal: 'Write a question for Jev, add more questions to the same pass, confirm the read, and start the run',
    steps: [
      'send 4 traces to a new Observe project',
      'save the org TypeSafe key through the endpoint AI Providers uses',
      'sign in through the sign-in page',
      'open Tracing from the sidebar and click the project\'s row, which opens its Traces view',
      'open the Traces view\'s Evaluate menu and choose Ask a question (Ask in the Insights hub)',
      'type a question, then click Add another question twice and type a question into each new box',
      'click Ask, read the confirm drawer for 4 traces, and close it with its Close button',
      'click Ask again and click Read all 4',
    ],
    backendChecks: [
      'POST /tracer/instant-eval/estimate/ answers rows_to_read 4 and needs_confirm true for the project\'s traces',
      'no POST /tracer/instant-eval/start/ is sent while the confirm drawer is opened and closed',
      'POST /tracer/instant-eval/start/ is sent confirmed for 4 rows with the 3 questions and returns a task_id, and PG holds its tracer_eval_task and tracer_instant_eval_run for the actor org with rows_requested 4',
    ],
    browserChecks: [
      'Ask a question opens /dashboard/insights/:id/ask, which says it came from Traces',
      'Add another question adds Question 2 and Question 3, and Ask stays on the page',
      'Ask opens a side drawer "Read all 4 traces?" ("runs" where live Topics is on, the hub\'s word for an agent project\'s traces) whose only contained primary button is Read all 4, and no start request is sent',
      'Close shuts the drawer and gives Ask focus again',
      'Read all 4 opens the run in the hub, at /dashboard/insights/:id/ask?run=<task_id>',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 + sign-in 2 UI_READY 120 + two navigation steps 120 + six UI_READY
  // browser waits 360 + API/PG and headroom 25.
  test.setTimeout(640_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-ask64-${suffix}`;
  const question = `Did the agent answer e2e-ask64-${suffix}?`;

  const { projectId, traceIds } = await test.step('seed: 4 traces in a new project', async () => {
    const req = await request.newContext();
    const traceIds: string[] = [];
    try {
      for (let i = 0; i < TRACES; i++) {
        const seeded = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
          rootAttributes: { 'input.value': `e2e-ask64-${suffix}-in-${i}`, 'output.value': `e2e-ask64-${suffix}-out-${i}` } });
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
    }, POLL.SPAN_VISIBLE).toEqual([traceIds.length]);
    const projectId = rows[0].project_id;
    await testInfo.attach('seeded', { contentType: 'application/json',
      body: JSON.stringify({ projectId, projectName, traceIds, organizationId: actor.organizationId }) });
    return { projectId, traceIds };
  });

  await test.step('seed: the org TypeSafe key', () => ensureTypesafeKey(actor));

  const title = drawerTitle(await topicsLive(actor, projectId));

  // Every start the page sends, from the first click on.
  const starts: string[] = [];
  page.on('request', r => {
    if (new URL(r.url()).pathname === START && r.method() === 'POST') starts.push(r.url());
  });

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

  await test.step('UI + API: Ask a question opens the hub\'s composer and counts the 4 traces, past the confirm size', async () => {
    await page.getByRole('button', { name: 'Evaluate', exact: true }).click();
    const estimated = page.waitForResponse(r => new URL(r.url()).pathname === ESTIMATE
      && r.request().method() === 'POST'
      && (r.request().postDataJSON() as { unit?: string } | null)?.unit === 'traces', { timeout: UI_READY });
    await page.getByRole('menu').getByRole('menuitem').filter({ hasText: ASK_A_QUESTION }).click();
    await ui(page).toHaveURL(url => url.pathname === `/dashboard/insights/${projectId}/ask`);
    await ui(page.getByText('From Traces', { exact: true })).toBeVisible();
    const response = await estimated;
    expect(response.request().postDataJSON()).toMatchObject({ project_id: projectId, unit: 'traces' });
    const estimate = (await response.json() as Estimate).result;
    await testInfo.attach('estimate', { contentType: 'application/json', body: JSON.stringify(estimate) });
    expect(estimate).toMatchObject({ population: TRACES, rows_to_read: TRACES, needs_confirm: true,
      confirm_rows: CONFIRM_ROWS });
    await ui(page.getByRole('radiogroup', { name: 'How many to read' })).toBeVisible();
  });

  const actions = page.getByTestId('ask-actions');
  const ask = actions.getByRole('button', { name: ASK, exact: true });
  const drawer = page.getByTestId('ask-confirm-drawer');

  await test.step('UI: Add another question adds Question 2 and Question 3, and Ask stays', async () => {
    await page.getByRole('textbox', { name: 'Question 1' }).fill(question);
    for (const [index, more] of MORE_QUESTIONS.entries()) {
      await page.getByRole('button', { name: ADD_QUESTION, exact: true }).click();
      const box = page.getByRole('textbox', { name: `Question ${index + 2}` });
      await ui(box).toBeVisible();
      await box.fill(more);
      await ui(ask).toBeVisible();
    }
    await ui(page.getByRole('textbox', { name: /^Question \d$/ })).toHaveCount(1 + MORE_QUESTIONS.length);
    await ui(ask).toBeEnabled();
    await testInfo.attach('composer', { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
  });

  await test.step('UI: Ask restates the read in a drawer with one primary action, and Close starts nothing', async () => {
    await ask.click();
    await ui(drawer.getByRole('heading', { name: title, exact: true })).toBeVisible();
    // MUI marks a variant="contained" color="primary" button with this class; AskPage.test.jsx
    // primaryButtons() reads the same marker. In the drawer it is the start alone.
    await ui(drawer.locator('button.MuiButton-containedPrimary')).toHaveText([READ_ALL]);
    await testInfo.attach('confirm', { body: await page.screenshot(), contentType: 'image/png' });
    await drawer.getByRole('button', { name: 'Close', exact: true }).click();
    await ui(drawer).toHaveCount(0);
    // The drawer gives focus back to the button that opened it.
    await ui(ask).toBeFocused();
    expect(starts).toEqual([]);
  });

  const taskId = await test.step('UI + API: Read all 4 launches the confirmed run', async () => {
    await ask.click();
    await ui(drawer.getByRole('heading', { name: title, exact: true })).toBeVisible();
    const started = page.waitForResponse(r => new URL(r.url()).pathname === START
      && r.request().method() === 'POST', { timeout: UI_READY });
    await drawer.getByRole('button', { name: READ_ALL, exact: true }).click();
    const response = await started;
    const body = await response.json() as Started;
    await testInfo.attach('start', { contentType: 'application/json',
      body: JSON.stringify({ request: response.request().postDataJSON(), status: response.status(), body }) });
    expect(response.status()).toBe(200);
    const sent = response.request().postDataJSON() as { config_ids: string[] };
    expect(sent).toMatchObject({ project_id: projectId, unit: 'traces', sample_size: null,
      confirm: true, confirmed_rows: TRACES });
    expect(sent.config_ids).toHaveLength(1 + MORE_QUESTIONS.length);
    expect(body.result).toMatchObject({ rows_requested: TRACES, population: TRACES });
    expect(starts).toHaveLength(1);
    await ui(page).toHaveURL(new RegExp(`/dashboard/insights/${projectId}/ask\\?run=${body.result.task_id}(&|$)`));
    return body.result.task_id;
  });

  await test.step('storage: the eval task and its Instant eval run, in the actor org', async () => {
    const rows = await probe.pg<{ project_id: string; spans_limit: number; unit: string; rows_requested: number }>(
      `SELECT t.project_id::text AS project_id, t.spans_limit, r.unit, r.rows_requested
         FROM tracer_eval_task t JOIN tracer_instant_eval_run r ON r.eval_task_id = t.id
        WHERE t.id = $1 AND r.organization_id = $2`,
      [taskId, actor.organizationId]);
    expect(rows).toEqual([{ project_id: projectId, spans_limit: TRACES, unit: 'traces', rows_requested: TRACES }]);
  });
  await testInfo.attach('trace-ids', { contentType: 'application/json', body: JSON.stringify(traceIds) });
});
