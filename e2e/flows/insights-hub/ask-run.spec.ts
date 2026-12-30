import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import type { TestActor } from '../../lib/provisioning';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The E2E frontend is built with VITE_INSIGHTS_HUB=on, so the hub exists, and
// the licensed customer is allowed Instant eval, so its Ask tab mounts Ask
// itself rather than the upgrade page INSIGHTSHUB-E2E-001 pins.
// lib/licensed-page-sign-in.ts: the browser starts signed out and the licensed
// actor signs in through the page.

// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });
// tracer/views/eval_task.py: pause_eval_task stops a running task's workflow
// (it refuses any other status); mark_eval_tasks_deleted removes a task that
// is not running.
const PAUSE_TASK = '/tracer/eval-task/pause_eval_task/';
const DELETE_TASKS = '/tracer/eval-task/mark_eval_tasks_deleted/';

// The live task this flow saves keeps answering every new trace until it is
// stopped; left behind, each run of the flow adds one more to the stack. A
// running task is paused first; one still pending is deleted at once.
let liveTask: string | undefined;
test.afterEach(async ({ actor }) => {
  if (!liveTask) return;
  const id = liveTask;
  liveTask = undefined;
  await actor.api.post(`${PAUSE_TASK}?eval_task_id=${encodeURIComponent(id)}`).catch(() => undefined);
  await actor.api.post(DELETE_TASKS, { eval_task_ids: [id] });
});

// frontend/src/routes/paths.js insightsHub: the hub, and one project's Ask tab.
const HUB = '/dashboard/insights';
const hubAsk = (projectId: string) => `${HUB}/${projectId}/ask`;
// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path
// insightsHub.root). Locator as flows/insights-hub/ask-composer.spec.ts.
const NAV_ITEM = /^Insights/;
// insights-hub/PickProject.jsx: the pick page's h2, once the project list has loaded.
const PICK_TITLE = 'Pick a project';
// insights-hub/HubFrame.jsx ProjectPicker: the header's picker (aria-label "Project"),
// one option per project, named by the project's name.
const PICKER = 'Project';
// useInstantEval.js startAskRun and page/useAskRun.js (tracer/views/instant_eval_scale.py).
const START = '/tracer/instant-eval/start/';
const SUMMARY = '/tracer/instant-eval/summary/';
// useInstantEval.js createContinuousTask: src/utils/axios.js endpoints.project.createEvalTask.
const CREATE_TASK = '/tracer/eval-task/';
// src/utils/axios.js endpoints.develop.apiKey.status / .create.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// The body AIProviders.jsx posts for a first TypeSafe key, as OBS-E2E-065
// sends it; e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
// Three traces is the confirm size (INSTANT_EVAL_CONFIRM_ROWS=3 in
// e2e/stack/backend/settings_e2e.py), so Ask starts at once.
const TRACES = 3;
// HubFrame.jsx: the hub's tab row.
const TAB_ROW = 'Insights tabs';
// page/AskPage.jsx Welcome: the empty Ask page's traces action.
const ASK_ABOUT_TRACES = 'Ask about recent traces';
// page/AskComposer.jsx: the hub's toast for an Ask with no question, a line of
// the hub's Ask tooltip, and the Observe caption the tooltip replaces.
const WRITE_A_QUESTION = 'Write a question first';
const TOOLTIP_LINE = 'Saved as a reusable Jev evaluator';
const OBSERVE_CAPTION = /Each question is saved as a Jev evaluator/;
// page/AskRunView.jsx: the hub's answer-type chip; the Live dot on the meta
// line (components/status-badge, status "live"), whose tooltip says since when
// it answers, as the design's (proto/js/ask.js ak-live: "Keeps answering every
// new trace since …").
const YES_NO_CHIP = 'Yes / No';
const LIVE = 'Live';
// page/AskRail.jsx: the past questions rail, whose live group's cards also read "Live".
const RAIL = 'Past questions';
const LIVE_TIP = /^Keeps answering every new trace since .+$/;
// page/AskOriginParts.jsx HubRunMenu: in the hub Keep answering is in the run's ⋯,
// as the design has it, with a confirm dialog and a toast saying where the eval is.
const MORE_ACTIONS = 'More actions';
const KEEP_ITEM = 'Keep answering';
const KEEP_DIALOG = 'Keep answering new traces?';
const KEEP_CONFIRM = 'Jev will answer this question for every new trace';
const TASK_SAVED = /^Keeps answering every new trace\. Saved as the eval /;

interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }
interface Summary { result: { status: string; total: number; answered: number; failed: number } }

/** Saves the org's TypeSafe key the way AI Providers does, unless a flow
 * earlier in this worker already saved it (the licensed actor is shared). */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

test('INSIGHTSHUB-E2E-019: ask a question in the hub, see the run say its answer type and finish, then keep it answering live', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-019', area: 'insights-hub',
    userGoal: 'Ask Jev a yes/no question from the Insights hub, be told what is missing before it can run, see the run show its answer type and say when it is done, and keep answering new traces live',
    steps: [
      'send 3 traces to a new Observe project',
      'save the org TypeSafe key through the endpoint AI Providers uses',
      'sign in through the sign-in page',
      'open Insights from the sidebar and pick the project in the header\'s project picker',
      'open the Ask tab from the tab row and choose Ask about recent traces',
      'press Enter on the dimmed Ask button with no question written',
      'type a yes/no question, hover Ask and click it',
      'wait on the run page for the run to finish',
      'open the run\'s More actions, click Keep answering, then Keep answering in its confirm',
    ],
    backendChecks: [
      'no POST /tracer/instant-eval/start/ is sent for the press with no question',
      'POST /tracer/instant-eval/start/ is sent unconfirmed for the 3 traces with one question and returns a task_id',
      'GET /tracer/instant-eval/summary/ reaches status completed with total 3, answered 3 and failed 0',
      'POST /tracer/eval-task/ saves a task, and PG tracer_eval_task holds it for the project as a continuous traces task that is pending or running',
    ],
    browserChecks: [
      'the Ask tab opens inside the hub\'s tab row',
      'with no question the Ask button is aria-disabled but not disabled, and Enter on it toasts "Write a question first" and moves focus to Question 1',
      'with a question the Ask tooltip says it is saved as a reusable Jev evaluator, and the Observe caption under the button is absent',
      'the run opens at /dashboard/insights/:id/ask?run=<task id>, headed by the question',
      'one success toast names the question and says 3 traces were answered, and the status line agrees',
      'the meta line starts with a Yes / No chip, not the words',
      'once the task is saved the meta line shows the Live dot, whose tooltip says it keeps answering every new trace since it started, on the same run page',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 + finish toast (EVAL_RESULT 90 + UI_READY 60) + sign-in and the
  // sidebar-to-project path (2 × 2 UI_READY) 240 + six UI_READY browser waits 360 +
  // API/PG and headroom 15.
  test.setTimeout(780_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-hubask19-${suffix}`;
  const question = `Did the agent answer e2e-hubask19-${suffix}?`;

  const projectId = await test.step('seed: 3 traces in a new project', async () => {
    const req = await request.newContext();
    const traceIds: string[] = [];
    try {
      for (let i = 0; i < TRACES; i++) {
        const seeded = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
          rootAttributes: { 'input.value': `e2e-hubask19-${suffix}-in-${i}`,
            'output.value': `e2e-hubask19-${suffix}-out-${i}` } });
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
    }, POLL.SPAN_VISIBLE).toEqual([TRACES]);
    await testInfo.attach('seeded', { contentType: 'application/json',
      body: JSON.stringify({ projectId: rows[0].project_id, projectName, traceIds, organizationId: actor.organizationId }) });
    return rows[0].project_id;
  });

  await test.step('seed: the org TypeSafe key', () => ensureTypesafeKey(actor));

  const actions = page.getByTestId('ask-actions');
  // In the hub the button reads "Ask"; the rows it reads are its tooltip's.
  const ask = actions.getByRole('button', { name: 'Ask', exact: true });
  const question1 = page.getByRole('textbox', { name: 'Question 1' });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands, as harness/licensed-page-sign-in.spec.ts waits for it.
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the sidebar\'s Insights and the header\'s picker open the project in the hub', async () => {
    // Scoped to the nav landmarks, so a link in page content that starts with "Insights" cannot match.
    const item = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });
    await ui(item).toHaveAttribute('href', HUB);
    await item.click();
    // The heading, not the landing URL: which tab's pick page the hub opens depends on its flags.
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
    await page.getByRole('combobox', { name: PICKER }).click();
    await page.getByRole('option', { name: projectName, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/[a-z]+(\\?|$)`));
    // Only the project's own frame shows its name in the picker (PickProject.jsx has none).
    await ui(page.getByRole('combobox', { name: PICKER })).toHaveValue(projectName);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the hub\'s Ask tab opens a new traces question', async () => {
    await page.getByRole('navigation', { name: TAB_ROW })
      .getByRole('button', { name: 'Ask', exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${hubAsk(projectId)}$`));
    await page.getByRole('button', { name: ASK_ABOUT_TRACES, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${hubAsk(projectId)}\\?new=1&unit=traces(&|$)`));
    await ui(question1).toBeVisible();
  });

  await test.step('UI + API: with no question, Enter on the dimmed Ask says what is missing', async () => {
    const starts: string[] = [];
    const onRequest = (r: { url(): string; method(): string }) => {
      if (new URL(r.url()).pathname === START && r.method() === 'POST') starts.push(r.url());
    };
    page.on('request', onRequest);
    // Dimmed, not disabled: it stays in the tab order and can be pressed.
    await ui(ask).toHaveAttribute('aria-disabled', 'true');
    await ui(ask).not.toHaveAttribute('disabled');
    await ask.focus();
    await page.keyboard.press('Enter');
    await ui(page.getByText(WRITE_A_QUESTION, { exact: true })).toBeVisible();
    await ui(question1).toBeFocused();
    page.off('request', onRequest);
    expect(starts).toEqual([]);
    await testInfo.attach('no-question', { body: await page.screenshot(), contentType: 'image/png' });
  });

  await test.step('UI: with a question, Ask is live and its tooltip says what it reads and saves', async () => {
    await question1.fill(question);
    await ui(ask).not.toHaveAttribute('aria-disabled', 'true');
    await ui(ask).toBeEnabled();
    await ask.hover();
    const tip = page.getByRole('tooltip').filter({ hasText: TOOLTIP_LINE });
    await ui(tip).toBeVisible();
    // What the Observe button names, the hub's tooltip says first.
    await ui(tip).toContainText(`Reads ${TRACES} traces`);
    await expect(actions.getByText(OBSERVE_CAPTION)).toHaveCount(0);
  });

  const run = await test.step('UI + API: Ask starts the run and opens it in the hub', async () => {
    const started = page.waitForResponse(r => new URL(r.url()).pathname === START
      && r.request().method() === 'POST', { timeout: UI_READY });
    await ask.click();
    const response = await started;
    const sent = response.request().postDataJSON() as { config_ids: string[] };
    const body = await response.json() as { result: { task_id: string } };
    await testInfo.attach('start', { contentType: 'application/json',
      body: JSON.stringify({ request: sent, status: response.status(), body }) });
    expect(response.status()).toBe(200);
    expect(sent).toMatchObject({ project_id: projectId, unit: 'traces', sample_size: null, confirm: false });
    expect(sent.config_ids).toHaveLength(1);
    const url = new RegExp(`${hubAsk(projectId)}\\?run=${body.result.task_id}(&|$)`);
    await ui(page).toHaveURL(url);
    await ui(page.getByRole('heading', { level: 1, name: question, exact: true })).toBeVisible();
    return { url, taskId: body.result.task_id };
  });

  await test.step('UI: one toast says the run finished, and the header shows its answer type', async () => {
    // The toast hides after a few seconds, so it is read as the run finishes,
    // before the API is asked.
    const toast = page.getByText(`“${question}” · ${TRACES} traces answered`, { exact: true });
    await expect(toast).toBeVisible({ timeout: POLL.EVAL_RESULT.timeout + UI_READY });
    await expect(toast).toHaveCount(1);
    await testInfo.attach('finished', { body: await page.screenshot(), contentType: 'image/png' });
    await ui(page.getByText(new RegExp(`^${TRACES} traces answered( in .+)?$`))).toBeVisible();
    await ui(page.getByText(YES_NO_CHIP, { exact: true })).toBeVisible();
    await expect(page.getByText(/^Yes \/ No · /)).toHaveCount(0);
  });

  await test.step('API: the run is completed with every trace answered', async () => {
    let summary: Summary['result'] | undefined;
    await expect.poll(async () => {
      summary = (await actor.api.get<Summary>(SUMMARY,
        { project_id: projectId, eval_task_id: run.taskId, tz: 'UTC' })).result;
      return summary.status;
    }, POLL.EVAL_RESULT).toBe('completed');
    expect(summary).toMatchObject({ total: TRACES, answered: TRACES, failed: 0 });
  });

  await test.step('UI + storage: Keep answering saves a live task, and the run goes Live in place', async () => {
    // The meta line's dot reads "Live". The rail (AskRail.jsx, aria-label
    // "Past questions") shows its own "Live" on the live question's card once
    // it hears of the task, so only a "Live" outside the rail is the run's.
    const live = page.getByText(LIVE, { exact: true })
      .locator(`xpath=self::*[not(ancestor::*[@aria-label="${RAIL}"])]`);
    await ui(page.getByRole('heading', { level: 1, name: question, exact: true })).toBeVisible();
    await expect(live).toHaveCount(0);
    await page.getByRole('button', { name: MORE_ACTIONS, exact: true }).click();
    await page.getByRole('menuitem', { name: KEEP_ITEM, exact: true }).click();
    const created = page.waitForResponse(r => new URL(r.url()).pathname === CREATE_TASK
      && r.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('dialog', { name: KEEP_DIALOG, exact: true }).filter({ hasText: KEEP_CONFIRM })
      .getByRole('button', { name: KEEP_ITEM, exact: true }).click();
    const response = await created;
    const body = await response.json() as { status: boolean; result: { id: string } };
    liveTask = body.result?.id;
    await testInfo.attach('live-task', { contentType: 'application/json',
      body: JSON.stringify({ request: response.request().postDataJSON(), status: response.status(), body }) });
    expect(response.ok()).toBe(true);
    expect(body.status).toBe(true);
    await ui(page.getByText(TASK_SAVED)).toBeVisible();
    const rows = await probe.pg<{ run_type: string; row_type: string; status: string }>(
      'SELECT run_type, row_type, status FROM tracer_eval_task WHERE id = $1 AND project_id = $2',
      [body.result.id, projectId]);
    await testInfo.attach('live-task-row', { contentType: 'application/json', body: JSON.stringify(rows) });
    expect(rows).toEqual([expect.objectContaining({ run_type: 'continuous', row_type: 'traces' })]);
    expect(['pending', 'running']).toContain(rows[0].status);
    await ui(live).toBeVisible();
    await expect(live).toHaveCount(1);
    await live.hover();
    await ui(page.getByRole('tooltip').filter({ hasText: LIVE_TIP })).toHaveText(LIVE_TIP);
    await expect(page).toHaveURL(run.url);
    await testInfo.attach('live', { body: await page.screenshot(), contentType: 'image/png' });
  });
});
