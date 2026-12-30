import type { Locator, Page, TestInfo } from '@playwright/test';
import { request } from '@playwright/test';
import { expect } from '../../lib/licensed-page-sign-in';
import { E2E } from '../../lib/env';
import { seedLiveTopics, type SessionOutcome } from '../../lib/live-topics-seed';
import { sendTrace } from '../../lib/otlp';
import type { TestActor } from '../../lib/provisioning';
import { POLL, type StateProbe } from '../../lib/state-probe';
import { topicsLive } from '../../lib/topics-live';
import { openLicensedTopics, seedProject, topicPath } from './hub-seed';

// Close the loop, the card on a live topic's page: what INSIGHTSHUB-E2E-026, -027 and -028 share. A
// project with real sessions in two topics, the way to the topic's page, and the two steps every path
// has, Create eval and Track, each checked on the page and in the store, with their Undo.
//
// Copy and locators, pinned from frontend/src/sections/topics/explore/topic: loop/LiveCloseLoop.jsx (the
// card), loop/LoopParts.jsx (LoopStep, CreatedDrawer, useUndo), loop/EvalStep.jsx, loop/TestsStep.jsx,
// loop/WatchStep.jsx, loop/loopModel.js and ConfirmStepDrawer.jsx.

// README's browser first-paint ceiling, not the default 10-second expect budget.
export const UI_READY = 60_000;
export const ui = expect.configure({ timeout: UI_READY });

// ---- The project -----------------------------------------------------------

interface FixtureSession {
  /** Which topic it is sorted into; null leaves it unsorted. */
  topic: 'refunds' | 'orders' | null;
  outcome: SessionOutcome;
  failure?: string;
  hoursAgo: number;
  /** What was asked and answered: one trace each. */
  turns: [ask: string, answer: string][];
}

const DROPPED = 'The refund was promised and never started';

/**
 * Nine sessions. "Refund status" holds six: three went wrong, one of them over two turns, two went right,
 * and nobody can tell how the last one ended. "Track an order" holds two and one is unsorted, for a step
 * that takes a session of another topic, or all of the project's, to be told from one that does not.
 */
export const SESSIONS = {
  twoTurns: { topic: 'refunds', outcome: 'unresolved', failure: DROPPED, hoursAgo: 5, turns: [
    ['Where is my refund?', 'It is on its way.'],
    ['You said that last week.', 'I can only repeat that it is on its way.']] },
  escalated: { topic: 'refunds', outcome: 'escalated', failure: DROPPED, hoursAgo: 9, turns: [
    ['My refund never came.', 'I will pass you on to a colleague.']] },
  leftMidway: { topic: 'refunds', outcome: 'abandoned', failure: DROPPED, hoursAgo: 14, turns: [
    ['Can you look up my refund?', 'Which order was it?']] },
  paidToCard: { topic: 'refunds', outcome: 'resolved', hoursAgo: 20, turns: [
    ['Did my refund go through?', 'Yes, it reached your card on Monday.']] },
  paidToBank: { topic: 'refunds', outcome: 'resolved', hoursAgo: 27, turns: [
    ['Is the refund for the lamp done?', 'It is: the bank has it since Tuesday.']] },
  unclear: { topic: 'refunds', outcome: 'unclear', hoursAgo: 33, turns: [
    ['A refund, hm.', 'What would you like to know?']] },
  parcelLost: { topic: 'orders', outcome: 'unresolved', failure: 'No parcel was looked up', hoursAgo: 7, turns: [
    ['Where is my parcel?', 'I cannot see it.']] },
  parcelFound: { topic: 'orders', outcome: 'resolved', hoursAgo: 12, turns: [
    ['Is my parcel close?', 'It arrives today.']] },
  unsorted: { topic: null, outcome: 'unclear', hoursAgo: 3, turns: [
    ['Do you sell gift cards?', 'We do.']] },
} satisfies Record<string, FixtureSession>;
export type SessionKey = keyof typeof SESSIONS;
const KEYS = Object.keys(SESSIONS) as SessionKey[];
const inTopic = (topic: string | null) => KEYS.filter((key) => SESSIONS[key].topic === topic);

/** The topic's sessions, by how the loop counts them (services/topics/loop.py case_result). */
export const REFUNDS = inTopic('refunds');
export const WENT_WRONG: SessionKey[] = ['twoTurns', 'escalated', 'leftMidway'];
export const WENT_RIGHT: SessionKey[] = ['paidToCard', 'paidToBank'];

export interface StoredSession {
  /** Its canonical id, TrajectDB `curated_trace_sessions.trace_session_id`. */
  id: string;
  externalId: string;
  /** One for each turn, in order. */
  traceIds: string[];
}

export interface LoopProject {
  projectId: string;
  projectName: string;
  topicId: string;
  topicName: string;
  otherTopicId: string;
  sessions: Record<SessionKey, StoredSession>;
  /** Sends one more session of a single turn to the project, now, and returns it once it is stored. */
  sendSession: (name: string, turn: [string, string]) => Promise<StoredSession>;
}

/** The ids of these sessions, sorted for a comparison with a set read from a store. */
export const idsOf = (loop: LoopProject, keys: readonly SessionKey[]) =>
  keys.map((key) => loop.sessions[key].id).sort();

/**
 * `label` names the flow, and `suffix`, which it mints, is in the name of every topic and session. Skips the
 * flow where live Topics is off: the card is live Topics', which the Standalone stack leaves off.
 */
export async function seedLoopProject(actor: TestActor, probe: StateProbe, testInfo: TestInfo,
  label: string, suffix: string): Promise<LoopProject> {
  const { id: projectId, name: projectName } = await seedProject(actor, probe, testInfo, label);
  testInfo.skip(!(await topicsLive(actor, projectId)), 'live Topics is off on this stack');
  const externalId = (name: string) => `e2e-${label}-${name}-${suffix}`;
  const sendTurns = async (name: string, startedAt: number, turns: readonly [string, string][]) => {
    const req = await request.newContext();
    try {
      const traceIds: string[] = [];
      for (const [index, [ask, answer]] of turns.entries()) {
        const start = BigInt(startedAt + index * 60_000) * 1_000_000n;
        const sent = await sendTrace(req, {
          collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
          resourceAttributes: { project_type: 'observe' }, startTimeUnixNano: start,
          rootAttributes: { 'session.id': externalId(name), 'input.value': ask, 'output.value': answer },
          childAttributes: { 'session.id': externalId(name), 'gen_ai.request.model': 'gpt-4o-mini' },
        });
        traceIds.push(sent.traceId);
      }
      return traceIds;
    } finally { await req.dispose(); }
  };
  const storedIds = async (names: readonly string[]) => {
    const found = new Map<string, string>();
    await expect.poll(async () => {
      const rows = await probe.tdb<{ id: string; external_session_id: string }>(
        `SELECT trace_session_id AS id, external_session_id FROM curated_trace_sessions FINAL
          WHERE project_id = {p:UUID} AND is_deleted = 0`, { p: projectId });
      for (const row of rows) found.set(row.external_session_id, row.id);
      return names.map((name) => found.has(externalId(name)));
    }, POLL.SPAN_VISIBLE).toEqual(names.map(() => true));
    return found;
  };

  const now = Date.now();
  const startedAt = (key: SessionKey) => now - SESSIONS[key].hoursAgo * 3_600_000;
  const traceIds = {} as Record<SessionKey, string[]>;
  await Promise.all(KEYS.map(async (key) => {
    traceIds[key] = await sendTurns(key, startedAt(key), SESSIONS[key].turns);
  }));
  const ids = await storedIds(KEYS);
  // A session is there with its first turn, so its other turns are waited for too.
  await expect.poll(async () => (await probe.tdb<{ id: string }>(
    'SELECT DISTINCT trace_id AS id FROM spans FINAL WHERE project_id = {p:UUID}', { p: projectId }))
    .map((row) => row.id).sort(), POLL.SPAN_VISIBLE).toEqual(Object.values(traceIds).flat().sort());
  const sessions = Object.fromEntries(KEYS.map((key) => [key, {
    id: ids.get(externalId(key))!, externalId: externalId(key), traceIds: traceIds[key],
  }])) as Record<SessionKey, StoredSession>;

  const readings = (keys: SessionKey[]) => keys.map((key) => {
    const session: FixtureSession = SESSIONS[key];
    return { id: sessions[key].id, startedAt: new Date(startedAt(key)).toISOString(),
      outcome: session.outcome, summary: session.turns[0][0], failure: session.failure };
  });
  const { topics: [refunds, orders] } = seedLiveTopics({
    organizationId: actor.organizationId, projectId,
    topics: [
      { name: `Refund status ${suffix}`, sessions: readings(REFUNDS) },
      { name: `Track an order ${suffix}`, sessions: readings(inTopic('orders')) },
    ],
  });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    projectId, projectName, organizationId: actor.organizationId, refunds, orders, sessions }) });
  return {
    projectId, projectName, topicId: refunds.id, topicName: refunds.name, otherTopicId: orders.id, sessions,
    sendSession: async (name, turn) => {
      const sent = await sendTurns(name, Date.now(), [turn]);
      const stored = await storedIds([name]);
      return { id: stored.get(externalId(name))!, externalId: externalId(name), traceIds: sent };
    },
  };
}

// src/utils/axios.js endpoints.develop.apiKey.status / .create, and the body AI Providers posts for a
// first TypeSafe key (OBS-E2E-065); e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }

/** Saves the key an eval's answers run on, unless a flow earlier in this worker did (the actor is shared). */
export async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter((one) => one.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

// tracer/views/eval_task.py: pause_eval_task stops a running task's workflow (it refuses any other
// status); mark_eval_tasks_deleted removes one that is not running. tracer/views/topics/alerts.py.
const PAUSE_TASK = '/tracer/eval-task/pause_eval_task/';
const DELETE_TASKS = '/tracer/eval-task/mark_eval_tasks_deleted/';
const ALERT = (id: string) => `/tracer/topics/alerts/${id}/`;

// tracer/views/topics/enable.py TopicSetupDisableView: what Turn off Topics in a project's settings posts.
const TOPICS_OFF = '/tracer/topics/setup/disable/';

/**
 * Leaves nothing at work in the project. A flow that failed before its Undo leaves a live eval, which answers
 * every new session until somebody stops it, and an alert, which is checked every hour. Topics itself is left on
 * by every flow, and the sweep looks at each live project every 90 seconds (tfc/temporal/topics/drain.py), on the
 * worker threads that other flows' evals wait for: on a stack that is kept, those projects would add up.
 */
export async function stopLoop(actor: TestActor, probe: StateProbe, projectId: string): Promise<void> {
  try {
    for (const { id } of (await evalTasks(probe, projectId)).filter((task) => task.run_type === 'continuous')) {
      await actor.api.post(`${PAUSE_TASK}?eval_task_id=${encodeURIComponent(id)}`).catch(() => undefined);
      await actor.api.post(DELETE_TASKS, { eval_task_ids: [id] });
    }
    for (const { id } of await topicAlerts(probe, projectId)) await actor.api.request('delete', ALERT(id));
  } finally {
    // Last: an alert can only be removed while Topics is on.
    await actor.api.post(TOPICS_OFF, { project_id: projectId });
  }
}

// ---- The page --------------------------------------------------------------

/** From wherever the app is: Insights in the sidebar, the project, its Topics, the topic's bar. */
export async function openTopic(page: Page, loop: LoopProject): Promise<void> {
  await openLicensedTopics(page, loop.projectId, loop.projectName);
  // Outcome bars, the view Topics opens on: a bar's link is named by its topic, its sessions and how they ended.
  await page.getByRole('link', { name: new RegExp(`^${loop.topicName} ${REFUNDS.length} Resolved`) }).click();
  await onTopic(page, loop);
}

/** The topic's page is the one that is open. */
export async function onTopic(page: Page, loop: LoopProject): Promise<void> {
  await ui(page).toHaveURL((url) => url.pathname === topicPath(loop.projectId, 'want', loop.topicId));
  await ui(page.getByRole('heading', { name: loop.topicName, level: 2, exact: true })).toBeVisible();
}

export type StepTitle = 'Create eval' | 'Build tests' | 'Track';
export const card = (page: Page) => page.getByRole('region', { name: 'Close the loop', exact: true });
/** A step's tile. Its text is its number, its title and what it makes, or, once done, its title and that. */
export const tile = (page: Page, title: StepTitle) =>
  card(page).getByRole('button').filter({ hasText: title });

/** The whole card at once: each step's tile to the letter, and how many of the three are done. */
export async function expectCard(page: Page, texts: Record<StepTitle, string>, done: number): Promise<void> {
  for (const [title, text] of Object.entries(texts) as [StepTitle, string][]) {
    await ui(tile(page, title)).toHaveText(text);
  }
  await ui(card(page).getByText(/^\d\/\d done$/)).toHaveText(`${done}/3 done`);
}

export const NOTHING_DONE: Record<StepTitle, string> = {
  'Create eval': `1Create eval${REFUNDS.length} sessions`,
  'Build tests': '2Build testsDataset or environment',
  Track: '3TrackResolution, hourly',
};
export const EVAL_DONE = 'Create evalDone';
// Six sessions are too few for the hourly check to judge a rate on (alerts.py MIN_UNITS 30), and the tile
// of an alert that is on says so.
export const TRACK_DONE = 'TrackOn · too few to judge yet';

export const drawer = (page: Page, name: string | RegExp) => page.getByRole('dialog', { name, exact: true });
/** What a drawer says of one of its rows. */
export const rowOf = (open: Locator, label: string) => open.locator('dt')
  .filter({ hasText: new RegExp(`^${label}$`) }).locator('xpath=following-sibling::dd[1]');

/** Undo in the drawer that is open: it says what goes, and goes only once Remove is pressed. */
export async function undoIn(page: Page, open: Locator, says: RegExp, toast: string): Promise<void> {
  await open.getByRole('button', { name: 'Undo', exact: true }).click();
  await ui(open.getByRole('alert')).toHaveText(says);
  await open.getByRole('button', { name: 'Remove', exact: true }).click();
  await ui(page.getByText(toast, { exact: true })).toBeVisible();
  await ui(open).toBeHidden();
}

// ---- Create eval -----------------------------------------------------------

export interface EvalTaskRow { id: string; name: string; run_type: string; row_type: string; status: string;
  asked_topic: string | null; evals: string[] }

/** The project's eval tasks that are there, oldest first. */
export const evalTasks = (probe: StateProbe, projectId: string) => probe.pg<EvalTaskRow>(
  `SELECT t.id::text AS id, t.name, t.run_type, t.row_type, t.status,
          t.filters->'instant_topic'->>'topic_id' AS asked_topic,
          ARRAY(SELECT e.customevalconfig_id::text FROM tracer_eval_task_evals e WHERE e.evaltask_id = t.id) AS evals
     FROM tracer_eval_task t WHERE t.project_id = $1 AND t.deleted = false ORDER BY t.created_at`, [projectId]);

/** The sessions a task answered, each with an answer and no error, sorted. */
async function answered(probe: StateProbe, taskId: string): Promise<string[]> {
  const rows = await probe.pg<{ id: string; ok: boolean }>(
    `SELECT trace_session_id::text AS id, (status = 'completed' AND NOT error AND (output_bool IS NOT NULL
            OR output_float IS NOT NULL OR NULLIF(output_str, '') IS NOT NULL
            OR COALESCE(output_str_list, '[]'::jsonb) <> '[]'::jsonb)) AS ok
       FROM tracer_eval_logger WHERE eval_task_id = $1 AND deleted = false`, [taskId]);
  return rows.map((row) => `${row.id}${row.ok ? '' : ' not answered'}`).sort();
}

export interface LoopEval { runId: string; liveId: string }

/**
 * Create eval, from its tile to its tick: the drawer says what is answered now, the press starts one run on
 * the topic and saves one live task on the same question, and the run answers the topic's sessions alone.
 */
export async function createEval(page: Page, probe: StateProbe, loop: LoopProject, testInfo: TestInfo): Promise<LoopEval> {
  await tile(page, 'Create eval').click();
  const open = drawer(page, 'Create eval');
  await ui(rowOf(open, 'Name')).toHaveText(loop.topicName);
  await ui(rowOf(open, 'Answers now')).toHaveText(`${REFUNDS.length} sessions`);
  await open.getByRole('button', { name: 'Create eval', exact: true }).click();
  await ui(page.getByText(`Eval created: “${loop.topicName}”. It now answers every new session.`, { exact: true }))
    .toBeVisible();
  await ui(open).toBeHidden();
  await ui(tile(page, 'Create eval')).toHaveText(EVAL_DONE);

  const tasks = await evalTasks(probe, loop.projectId);
  await testInfo.attach('eval-tasks', { contentType: 'application/json', body: JSON.stringify(tasks) });
  expect(tasks.map(({ run_type, row_type, asked_topic }) => ({ run_type, row_type, asked_topic }))).toEqual([
    { run_type: 'historical', row_type: 'sessions', asked_topic: loop.topicId },
    { run_type: 'continuous', row_type: 'sessions', asked_topic: null },
  ]);
  const [run, live] = tasks;
  expect(live.evals).toHaveLength(1);
  expect(run.evals).toEqual(live.evals);
  await expect.poll(async () => (await evalTasks(probe, loop.projectId)).find((task) => task.id === run.id)?.status,
    POLL.EVAL_RESULT).toBe('completed');
  expect(await answered(probe, run.id)).toEqual(idsOf(loop, REFUNDS));
  return { runId: run.id, liveId: live.id };
}

/** The live eval answers a session sent after it was made, and none of the topic's again. */
export async function answersNewSession(probe: StateProbe, loop: LoopProject, made: LoopEval): Promise<void> {
  // A pass of it has ended before the session is sent, so only a later one can answer it.
  await expect.poll(async () => (await probe.pg<{ status: string; passed: boolean }>(
    'SELECT status, continuous_cursor IS NOT NULL AS passed FROM tracer_eval_task WHERE id = $1', [made.liveId]))[0],
  POLL.EVAL_RESULT).toEqual({ status: 'running', passed: true });
  const later = await loop.sendSession('later', ['Has my refund left?', 'It left this morning.']);
  await expect.poll(() => answered(probe, made.liveId), POLL.EVAL_RESULT).toEqual([later.id]);
}

/** The eval in Tasks, reached from its drawer, and back. */
export async function seeEvalInTasks(page: Page, loop: LoopProject, made: LoopEval): Promise<void> {
  await tile(page, 'Create eval').click();
  const open = drawer(page, `Eval “${loop.topicName}”`);
  await ui(rowOf(open, 'Runs on')).toHaveText('Every new session');
  await ui(rowOf(open, 'Status')).toHaveText('Answering');
  await open.getByRole('button', { name: 'Open in Tasks', exact: true }).click();
  await ui(page).toHaveURL((url) => url.pathname === `/dashboard/tasks/${made.liveId}`);
  await ui(page.getByText(new RegExp(`Did the agent get this right for “${loop.topicName}”`)).first()).toBeVisible();
  await page.goBack();
  await onTopic(page, loop);
}

/** Undo of the eval: the live task and what it answered go; the run's answers on the topic stay in Ask. */
export async function undoEval(page: Page, probe: StateProbe, loop: LoopProject, made: LoopEval): Promise<void> {
  await tile(page, 'Create eval').click();
  await undoIn(page, drawer(page, `Eval “${loop.topicName}”`),
    /^This stops it for new sessions and removes it from Tasks/,
    `Undone. New sessions are no longer answered for “${loop.topicName}”.`);
  await ui(tile(page, 'Create eval')).toHaveText(NOTHING_DONE['Create eval']);
  expect((await evalTasks(probe, loop.projectId)).map((task) => task.id)).toEqual([made.runId]);
  expect(await answered(probe, made.liveId)).toEqual([]);
  expect(await answered(probe, made.runId)).toEqual(idsOf(loop, REFUNDS));
}

// ---- Track -----------------------------------------------------------------

export interface AlertRow { id: string; name: string; topic_id: string; metric_type: string; kind: string; measure: string;
  threshold: number; emails: string[]; is_mute: boolean }

/** The project's alerts that are there. */
export const topicAlerts = (probe: StateProbe, projectId: string) => probe.pg<AlertRow>(
  `SELECT id::text AS id, name, metric AS topic_id, metric_type, filters->>'kind' AS kind, filters->>'measure' AS measure,
          critical_threshold_value AS threshold, notification_emails AS emails, is_mute
     FROM tracer_useralertmonitor WHERE project_id = $1 AND deleted = false ORDER BY created_at`, [projectId]);

/** Track, from its tile to its tick: one alert on this topic, on the line the form showed, to who it said. */
export async function track(page: Page, probe: StateProbe, loop: LoopProject, email: string): Promise<AlertRow> {
  await tile(page, 'Track').click();
  const open = drawer(page, 'Track');
  const line = open.getByLabel('Resolution back above (%)', { exact: true });
  await ui(line).toBeVisible();
  await line.fill('80');
  await ui(open.getByText(`Tell me when ${loop.topicName} is back above 80%`, { exact: true })).toBeVisible();
  await ui(rowOf(open, 'Send to')).toHaveText(email);
  await open.getByRole('button', { name: 'Save alert', exact: true }).click();
  await ui(page.getByText(`Alert saved: we will tell ${email} when ${loop.topicName} is back above 80%.`, { exact: true }))
    .toBeVisible();
  await ui(open).toBeHidden();
  await ui(tile(page, 'Track')).toHaveText(TRACK_DONE);
  const alerts = await topicAlerts(probe, loop.projectId);
  expect(alerts).toEqual([{ id: expect.any(String), name: expect.any(String), topic_id: loop.topicId,
    metric_type: 'topic_measure', kind: 'measure_above', measure: 'resolution_rate', threshold: 0.8,
    emails: [email], is_mute: false }]);
  return alerts[0];
}

const alertDrawer = (page: Page, loop: LoopProject) => drawer(page, `Alert: ${loop.topicName} is back above 80%`);

/** The alert in Alerts, reached from its drawer, and back. */
export async function seeAlertInAlerts(page: Page, loop: LoopProject, alert: AlertRow): Promise<void> {
  await tile(page, 'Track').click();
  const open = alertDrawer(page, loop);
  await ui(rowOf(open, 'Status')).toHaveText('On');
  await open.getByRole('button', { name: 'Open in Alerts', exact: true }).click();
  await ui(page).toHaveURL((url) => url.pathname === '/dashboard/alerts');
  await ui(page.locator(`[data-alert-row-id="${alert.id}"]`)).toContainText(alert.name);
  await page.goBack();
  await onTopic(page, loop);
}

/** Undo of the alert: it is gone from Alerts. */
export async function undoTrack(page: Page, probe: StateProbe, loop: LoopProject): Promise<void> {
  await tile(page, 'Track').click();
  await undoIn(page, alertDrawer(page, loop),
    new RegExp(`^This removes it from Alerts. Nobody is told about “${loop.topicName}” any more.`),
    `Undone. The alert on “${loop.topicName}” was removed.`);
  await ui(tile(page, 'Track')).toHaveText(NOTHING_DONE.Track);
  expect(await topicAlerts(probe, loop.projectId)).toEqual([]);
}
