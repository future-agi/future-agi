import { request } from '@playwright/test';
import type { Response } from '@playwright/test';
import { fileURLToPath } from 'node:url';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import type { TestActor } from '../../lib/provisioning';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';
import { changesPath, hubTab, openLicensedTopics } from './hub-seed';

// What this flow needs from the stack, and where each piece comes from:
// - lib/licensed-page-sign-in.ts: the browser starts signed out and the licensed actor signs in
//   through the page (Insights and Instant eval are allowed for its org, settings_e2e.py).
// - WHY_EXPLAINER on in the backend and worker env, as INSIGHTSHUB-E2E-022 needs it.
// - The org's TypeSafe key: a re-score runs on Jev, and rescore.py _check_jev_key refuses a start
//   without it.
//
// The seed. The eval, its two versions, its config, the traces and the explanation are all made
// through the API and the collector, and the explanation is run by the real Why workflow. Two
// things no API writes already aged, and the harness has no clock control: when version 2 was made
// (the eval lane dates the change by it, collectors/eval.py _version_events) and the eval's results
// on the aged traces (the eval series and the re-score's sample read the eval logger by its
// created_at, why_events.py _scored_rows). why_rescore_seed.py plants those two through the ORM in
// the backend container, as lib/insights-report-seed.ts plants a completed report.
//
// What it does not claim: what the re-score finds (the stack's Jev answers are a stand-in's, so the
// scores, split and sentence are not asserted, only that both versions answered every row), the
// "Check it" same-days check, and the eval's own Evals pages.

// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });
// An explanation's workflow reaching a terminal status, as INSIGHTSHUB-E2E-022 waits for it
// (tfc/temporal/why/client.py RUN_TIMEOUT: a few ClickHouse reads per stage).
const WHY_RUN = { timeout: 180_000, intervals: [2_000, 5_000] };

// tracer/views/eval_task.py: pause_eval_task stops a running task's workflow; a task that is not
// running is removed by mark_eval_tasks_deleted. A re-score's run is historical and ends by itself
// once both versions answered its rows, and the flow waits for that. Only a run the flow left
// running (a failure before that wait) is stopped here. Both calls are best effort: the eval-task
// views scope tasks by their visible evals, and a re-score's pinned copies are hidden
// (RESCORE_CONFIG_KEY), so they may answer "No eval tasks found" for it (seen on the live stack).
const PAUSE_TASK = '/tracer/eval-task/pause_eval_task/';
const DELETE_TASKS = '/tracer/eval-task/mark_eval_tasks_deleted/';
let liveTask: string | undefined;
test.afterEach(async ({ actor }) => {
  if (!liveTask) return;
  const id = liveTask;
  liveTask = undefined;
  await actor.api.post(`${PAUSE_TASK}?eval_task_id=${encodeURIComponent(id)}`).catch(() => undefined);
  await actor.api.post(DELETE_TASKS, { eval_task_ids: [id] }).catch(() => undefined);
});

// src/utils/axios.js endpoints.develop.apiKey.status / .create; the body AIProviders.jsx posts for
// a first TypeSafe key, as ask-run.spec.ts sends it.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
// A Jev pass/fail evaluator, with the create-v2 body flows/evals/jev-evaluator-models.spec.ts
// (backend check 4) sends. Its versions are made by EvalTemplateVersionCreateView
// (model_hub/views/separate_evals.py), which makes each new one the default.
const TEMPLATES = '/model-hub/eval-templates/';
const JEV_MODEL = 'jev-latest';
const RUBRIC = 'Judge whether {{output}} answers the request.';
const RUBRIC_V2 = 'Judge whether {{output}} answers the request in full, with no apology.';
// The eval config body useInstantEval.js resolveEvaluators posts (src/utils/axios.js
// endpoints.project.createEvalTaskConfig), reading each trace's output.
const EVAL_CONFIGS = '/tracer/custom-eval-config/';
const MAPPING = { output: 'output' };
// why/whyList.js startExplanation; the body the Observe graph's "Explain change" sends for an eval
// (observeGraphScope.js metric {type: eval_metric, id}, hourly buckets). The server adds the eval's
// output type (tracer/views/why.py).
const EXPLANATIONS = '/tracer/why/explanations/';
const BUCKET = 'hour';
// whyRescore.js requestRescore; tracer/views/why_rescore.py.
const RESCORE = '/tracer/why/rescore/';
const CONFIRM_REQUIRED = 'confirm_required';
// Terminal statuses of tracer/models/why.py WhyExplanation.STATUS_CHOICES.
const TERMINAL = /^(completed|failed)$/;
// The browser's own reads go to the backend at E2E.apiUrl (src/utils/axios.js HOST_API).
const fromApi = (url: URL) => url.origin === new URL(E2E.apiUrl).origin;

// hub-seed.ts hubTab; ChangeTemplate.jsx: the reports rail's template row that opens What changed;
// why/whatChanged.js CHANGES_TITLE and WhyListPage.jsx's card (why-list-row).
const CHANGE_TEMPLATE = 'Why did a number change?';
const LIST_TITLE = 'What changed';
const LIST_ROW = 'why-list-row';
// why/Hero.jsx: <section aria-label="The answer"> holds the headline; explain.py _verdict heads an
// eval's own change "Eval changed: <eval> v<n>".
const ANSWER = 'The answer';
// why/WhyPage.jsx PageMenu: the ⋯ button; whyRescore.js rescoreOffer labels the item
// "Re-score with v<n>" and Rescore.jsx RescoreDialog titles its confirmation "<label>?".
const MORE_ACTIONS = 'More actions';
const RESCORE_ITEM = 'Re-score with v2';
const RESCORE_DIALOG = 'Re-score with v2?';
const RESCORE_CONFIRM = 'why-rescore-confirm';
// Rescore.jsx RescoreFindings heading, with the re-score's own unit (whyRescore.js rescoreModel).
const FINDINGS = 'The same traces, scored both ways';
// Rescore.jsx RescoreGrid: each side of the change scored with both versions.
const RESCORE_GRID = 'why-rescore-grid';

// The seed: one trace an hour, planted already aged as INSIGHTSHUB-E2E-022 plants its traces. The
// eval passed the earlier six and failed the later six; version 2 was made ten minutes before the
// first failing hour, inside the 3 days a change may land before the onset (explain.py FIT_BEFORE).
const HOUR_MS = 3_600_000;
const DAY_MS = 24 * HOUR_MS;
const MID_HOUR_MS = 30 * 60_000;
const SPAN_NS = 50_000_000n; // lib/otlp.ts's default span length.
const BEFORE_HOURS = [14, 13, 12, 11, 10, 9];
const AFTER_HOURS = [8, 7, 6, 5, 4, 3];
const SEED = [
  ...BEFORE_HOURS.map(hoursAgo => ({ hoursAgo, passed: true })),
  ...AFTER_HOURS.map(hoursAgo => ({ hoursAgo, passed: false })),
];
const V2_BEFORE_ONSET_MS = 10 * 60_000;
const V1_AGE_MS = 3 * DAY_MS;
const WINDOW_MS = 7 * DAY_MS;
// rescore.py SAMPLE_PER_WINDOW (200) is above both sides, so every row is sampled; each is answered
// by both versions (QUESTIONS = 2).
const SIDE_ROWS = BEFORE_HOURS.length;
const QUESTIONS = 2;

type Envelope<T> = { status: boolean; result: T };
type ProviderStatus = Envelope<{ providers: { provider: string; has_key: boolean }[] }>;
type VersionRow = { id: string; version_number: number; is_default: boolean };
type LoggedRow = { trace_id: string; passed: number; at_ms: string };
type ExplanationRow = { status: string; error: string; family: string | null; verdict_kind: string | null;
  headline: string | null; cause: { kind?: string; label?: string; diff?: Record<string, unknown> } | null };
type Quote = { unit: string; rows: { before: number; after: number }; answers: number;
  credits: number | null; minutes: number; allowed: boolean; needs_confirm: boolean };
type ConfirmBody = { status: boolean; code: string; result: { quote: Quote; old: string; new: string } };
type Started = { id: string; status: string; unit: string; old: { label: string; version: number | null };
  new: { label: string; version: number | null }; rows: { before: number; after: number } };
type RescoreRow = { id: string; status: string; unit: string; organization_id: string; created_by: string | null;
  config_id: string; old_version_id: string; new_version_id: string; old_config_id: string;
  new_config_id: string; eval_task_id: string; before_ids: string[]; after_ids: string[] };
type CopyRow = { id: string; pinned_version_id: string; side: string };
type TaskRow = { run_type: string; row_type: string; config_ids: string[]; ids: string[]; evals: string[];
  rows_requested: number; questions: number; unit: string };

/** A wait armed ahead of the action that answers it (as why-explain-number.spec.ts arms them). */
function armed<T>(wait: Promise<T>): Promise<T> {
  wait.catch(() => undefined);
  return wait;
}

/** Saves the org's TypeSafe key the way AI Providers does, unless a flow earlier in this worker
 * already saved it (the licensed actor is shared), as ask-run.spec.ts does. */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

const isRescorePost = (r: Response, confirmed: boolean) => {
  const url = new URL(r.url());
  if (r.request().method() !== 'POST' || !fromApi(url) || url.pathname !== RESCORE) return false;
  const sent = r.request().postDataJSON() as { confirmed_rows?: number };
  return confirmed === (sent.confirmed_rows !== undefined);
};

test('INSIGHTSHUB-E2E-025: re-score an eval\'s own change from its Why page with the versions before and after it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-025', area: 'insights-hub',
    userGoal: 'When a new version of an eval explains why its pass rate dropped, re-score the same traces with the version before and the version after from the explanation page: read the estimate, then confirm, see the re-score start and see it finish.',
    steps: [
      'send 12 hourly traces to a new Observe project, the newest 3 hours old',
      'save the org TypeSafe key through the endpoint AI Providers uses',
      'make a Jev pass/fail eval through the API, then its version 2, and add it to the project',
      'plant, in the backend container, when version 2 was made (10 minutes before the 8th hour back) and the eval\'s results on the traces: the earlier 6 passed, the later 6 failed',
      'start an explanation of the eval\'s pass rate over the last 7 days, hourly, through the API, and wait for it to finish',
      'sign in through the sign-in page, open Insights from the sidebar and pick the project',
      'open the Insights tab from the tab row, then its "Why did a number change?" row',
      'open the explanation from What changed',
      'open More actions and pick "Re-score with v2", read the estimate, then press Re-score',
      'wait for the re-score to finish, reload the page and open More actions again',
    ],
    backendChecks: [
      'ClickHouse spans FINAL holds the 12 seeded traces under one project, and the eval logger mirror (newest version of each row) holds the eval\'s 12 results at the seeded hours, the earlier 6 passed and the later 6 failed',
      'PG tracer_why_explanation: the explanation the API started completes with family measurement and verdict eval_changed, and its cause is the eval\'s change to version 2 (event kind eval, diff.new_version_id the version 2 id, diff.old_version_id the version 1 id, diff.version 2)',
      'Opening Re-score sends POST /tracer/why/rescore/ with the explanation id alone. It answers 409 confirm_required with the estimate: traces, 6 before and 6 after, 24 answers, versions "<eval> v1" and "<eval> v2". PG tracer_why_rescore then holds no row for the explanation',
      'Re-score sends POST /tracer/why/rescore/ with confirmed_rows 12 and confirm equal to the estimate\'s needs_confirm, and answers 201 with a running re-score over traces from v1 to v2 with 6 rows a side',
      'PG tracer_why_rescore holds exactly that re-score: the actor\'s org, created by the actor, the seeded eval, old version 1 and new version 2, its 6 earlier and 6 later traces. Its two eval copies are pinned to version 1 and version 2. Its eval task is a historical traces run asking both copies about the 12 traces, with one tracer_instant_eval_run of 12 rows and 2 questions',
      'The run\'s task completes with all 24 answers (12 traces x 2 versions) completed in PG tracer_eval_logger, and the explanation read GET /tracer/why/explanations/<id>/ then carries that re-score, completed, with 12 traces answered by both versions',
    ],
    browserChecks: [
      'The Insights tab\'s "Why did a number change?" opens What changed, which lists the one explanation; it opens the explanation page',
      'The answer\'s headline reads "Eval changed: <eval> v2"',
      'More actions offers "Re-score with v2"; its dialog is titled "Re-score with v2?" and says it scores the same 12 traces (6 before the change, 6 after) with both versions',
      'Re-score shows a toast naming both versions, and the page then shows "The same traces, scored both ways"',
      'Once finished, the reopened page shows the grid of both sides scored both ways with no progress line, and More actions offers "Re-score with v2" as a checked toggle',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 + CDC_VISIBLE 180 + WHY_RUN 180 + EVAL_RESULT 90 + sign-in and the hub pick
  // (2 x 2 UI_READY) 240 + nine UI_READY browser waits 540 + API calls, the seed script and PG
  // reads 155.
  test.setTimeout(1_400_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-whyrescore-${suffix}`;
  const evalName = `E2E answered ${suffix}`;
  const top = Math.floor(Date.now() / HOUR_MS) * HOUR_MS;
  const onset = top - AFTER_HOURS[0] * HOUR_MS;
  const traces: { traceId: string; rootSpanId: string; at: string; passed: boolean }[] = [];

  await test.step('seed: 12 hourly traces into a minted project', async () => {
    const req = await request.newContext();
    try {
      for (const { hoursAgo, passed } of SEED) {
        const startMs = top - hoursAgo * HOUR_MS + MID_HOUR_MS;
        const start = BigInt(startMs) * 1_000_000n;
        const trace = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
          startTimeUnixNano: start, endTimeUnixNano: start + SPAN_NS,
          rootAttributes: { 'input.value': `e2e-whyrescore-${suffix}-in-${hoursAgo}`,
            'output.value': `e2e-whyrescore-${suffix}-out-${hoursAgo}` } });
        traces.push({ traceId: trace.traceId, rootSpanId: trace.spanIds[0], at: new Date(startMs).toISOString(), passed });
      }
    } finally {
      await req.dispose();
      await testInfo.attach('seeded-traces', { contentType: 'application/json',
        body: JSON.stringify({ projectName, organizationId: actor.organizationId, traces }) });
    }
  });

  const projectId = await test.step('backend check 1a: ClickHouse holds the 12 traces under one project', async () => {
    let rows: { project_id: string; trace_id: string }[] = [];
    await expect.poll(async () => {
      rows = await probe.ch<{ project_id: string; trace_id: string }>(
        `SELECT DISTINCT toString(project_id) AS project_id, trace_id FROM spans FINAL
          WHERE trace_id IN (SELECT arrayJoin(JSONExtract({ids:String}, 'Array(String)')))`,
        { ids: JSON.stringify(traces.map(t => t.traceId)) });
      return rows.map(row => row.trace_id).sort();
    }, POLL.SPAN_VISIBLE).toEqual(traces.map(t => t.traceId).sort());
    const projects = [...new Set(rows.map(row => row.project_id))];
    expect(projects).toHaveLength(1);
    return projects[0];
  });

  await test.step('seed: the org TypeSafe key', () => ensureTypesafeKey(actor));

  const seeded = await test.step('seed: a Jev pass/fail eval with versions 1 and 2, on the project', async () => {
    const template = await actor.api.post<Envelope<{ id: string }>>(`${TEMPLATES}create-v2/`, {
      name: `e2e-whyrescore-${suffix}`, eval_type: 'llm', instructions: RUBRIC, model: JEV_MODEL,
      output_type: 'pass_fail', pass_threshold: 0.5,
    });
    const templateId = template.result.id;
    const versions = () => probe.pg<VersionRow>(
      `SELECT id::text AS id, version_number, is_default FROM model_hub_eval_template_version
        WHERE eval_template_id = $1 AND deleted = false ORDER BY version_number`, [templateId]);
    // A template saved published has its version 1 (separate_evals.py create_version on publish);
    // one saved as a draft has none, so its first save here is version 1.
    if ((await versions()).length === 0) await actor.api.post(`${TEMPLATES}${templateId}/versions/create/`, {});
    const made = await actor.api.post<Envelope<{ id: string; version_number: number; is_default: boolean }>>(
      `${TEMPLATES}${templateId}/versions/create/`, { criteria: RUBRIC_V2 });
    const read = await versions();
    expect(read.map(v => ({ n: v.version_number, d: v.is_default })))
      .toEqual([{ n: 1, d: false }, { n: 2, d: true }]);
    expect(made.result).toMatchObject({ id: read[1].id, version_number: 2, is_default: true });
    const config = await actor.api.post<Envelope<{ id: string }>>(EVAL_CONFIGS, {
      project: projectId, eval_template: templateId, name: evalName, model: JEV_MODEL, mapping: MAPPING,
      error_localizer: false, config: { mapping: MAPPING, run_config: { model: JEV_MODEL } },
    });
    const out = { templateId, configId: config.result.id, v1: read[0].id, v2: read[1].id };
    await testInfo.attach('eval', { contentType: 'application/json', body: JSON.stringify(out) });
    return out;
  });

  await test.step('seed: plant when version 2 was made, and the eval\'s results on the traces', async () => {
    const out = runSeedScript(resolveBackendContainer(),
      fileURLToPath(new URL('./why_rescore_seed.py', import.meta.url)), `why-rescore-seed-${seedSuffix()}.py`, {
        SEED_ORG_ID: actor.organizationId,
        SEED_PROJECT_ID: projectId,
        SEED_CONFIG_ID: seeded.configId,
        SEED_VERSIONS: JSON.stringify([
          { id: seeded.v1, at: new Date(onset - V1_AGE_MS).toISOString() },
          { id: seeded.v2, at: new Date(onset - V2_BEFORE_ONSET_MS).toISOString() },
        ]),
        SEED_ROWS: JSON.stringify(traces.map(t => ({ trace_id: t.traceId, span_id: t.rootSpanId, at: t.at,
          passed: t.passed }))),
      }) as { rowIds: string[] };
    await testInfo.attach('eval-results', { contentType: 'application/json', body: JSON.stringify(out) });
    expect(out.rowIds).toHaveLength(SEED.length);
  });

  await test.step('backend check 1b: the eval logger mirror holds the 12 results at their hours', async () => {
    // tracer_eval_logger is the PeerDB mirror (eval_logger_table.py DEFAULT_EVAL_LOGGER_TABLE);
    // the newest version of each row, as the product reads it (why_events.py _scored_rows), so
    // the planted created_at is what is read.
    let rows: LoggedRow[] = [];
    try {
      await expect.poll(async () => {
        rows = await probe.ch<LoggedRow>(
          `SELECT toString(trace_id) AS trace_id, toUInt8(output_bool) AS passed,
             toString(toUnixTimestamp64Milli(toDateTime64(created_at, 3))) AS at_ms
           FROM (SELECT * FROM tracer_eval_logger WHERE toString(custom_eval_config_id) = {c:String}
             ORDER BY _peerdb_version DESC LIMIT 1 BY id)`,
          { c: seeded.configId });
        return rows.map(row => `${row.trace_id}:${Number(row.passed)}:${new Date(Number(row.at_ms)).toISOString()}`).sort();
      }, POLL.CDC_VISIBLE).toEqual(traces.map(t => `${t.traceId}:${t.passed ? 1 : 0}:${t.at}`).sort());
    } finally {
      await testInfo.attach('eval-mirror', { contentType: 'application/json', body: JSON.stringify(rows) });
    }
  });

  const explanationId = await test.step('seed + backend check 2: the explanation finds the eval\'s own change', async () => {
    const end = top + HOUR_MS;
    const started = await actor.api.post<Envelope<{ id: string; status: string }>>(EXPLANATIONS, {
      project_id: projectId, metric: { type: 'eval_metric', id: seeded.configId },
      start: new Date(end - WINDOW_MS).toISOString(), end: new Date(end).toISOString(), bucket: BUCKET,
    });
    const id = started.result.id;
    let last: ExplanationRow[] = [];
    try {
      await expect.poll(async () => {
        last = await probe.pg<ExplanationRow>(
          `SELECT status, error, result->>'family' AS family, result #>> '{verdict,kind}' AS verdict_kind,
             result #>> '{verdict,headline}' AS headline,
             (SELECT e FROM jsonb_array_elements(COALESCE(result->'events', '[]'::jsonb)) e
               WHERE e->>'id' = result->>'cause_event_id') AS cause
           FROM tracer_why_explanation WHERE id = $1 AND project_id = $2`, [id, projectId]);
        return last.map(row => row.status).join(',');
      }, WHY_RUN).toMatch(TERMINAL);
    } finally {
      await testInfo.attach('explanation', { contentType: 'application/json', body: JSON.stringify({ id, rows: last }) });
    }
    expect(last.map(row => ({ status: row.status, family: row.family, kind: row.verdict_kind,
      cause: row.cause?.kind, diff: row.cause?.diff && {
        new: row.cause.diff.new_version_id, old: row.cause.diff.old_version_id, version: row.cause.diff.version } })))
      .toEqual([{ status: 'completed', family: 'measurement', kind: 'eval_changed', cause: 'eval',
        diff: { new: seeded.v2, old: seeded.v1, version: 2 } }]);
    return id;
  });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: open Insights and pick the project', async () => {
    await openLicensedTopics(page, projectId, projectName);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the Insights tab\'s "Why did a number change?" lists the explanation, which opens', async () => {
    await hubTab(page, 'Insights').click();
    await page.getByRole('link', { name: CHANGE_TEMPLATE, exact: true }).click();
    await ui(page).toHaveURL(url => url.pathname === changesPath(projectId));
    await ui(page.getByRole('heading', { level: 2, name: LIST_TITLE, exact: true })).toBeVisible();
    const rows = page.getByTestId(LIST_ROW);
    await ui(rows).toHaveCount(1);
    await ui(rows).toHaveAttribute('href', changesPath(projectId, explanationId));
    await rows.click();
    await ui(page).toHaveURL(url => url.pathname === changesPath(projectId, explanationId));
    await ui(page.getByRole('region', { name: ANSWER, exact: true }).getByRole('heading', { level: 3 }))
      .toHaveText(`Eval changed: ${evalName} v2`);
    await testInfo.attach('why-page', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: 4 * UI_READY });

  const dialog = page.getByRole('dialog', { name: RESCORE_DIALOG, exact: true });

  const quote = await test.step('UI + API: Re-score with v2 reads the estimate and starts nothing (backend check 3)', async () => {
    const asked = armed(page.waitForResponse(r => isRescorePost(r, false), { timeout: UI_READY }));
    await page.getByRole('button', { name: MORE_ACTIONS, exact: true }).click();
    await page.getByRole('menuitem', { name: RESCORE_ITEM, exact: true }).click();
    const response = await asked;
    const body = await response.json() as ConfirmBody;
    await testInfo.attach('estimate', { contentType: 'application/json', body: JSON.stringify({
      request: response.request().postDataJSON(), status: response.status(), body }) });
    expect(response.request().postDataJSON()).toEqual({ explanation_id: explanationId });
    expect(response.status()).toBe(409);
    expect(body.code).toBe(CONFIRM_REQUIRED);
    expect({ unit: body.result.quote.unit, rows: body.result.quote.rows, answers: body.result.quote.answers,
      old: body.result.old, new: body.result.new }).toEqual({ unit: 'traces',
      rows: { before: SIDE_ROWS, after: SIDE_ROWS }, answers: 2 * SIDE_ROWS * QUESTIONS,
      old: `${evalName} v1`, new: `${evalName} v2` });
    await ui(dialog).toBeVisible();
    // whyRescore.js quoteText: the first sentence; the cost sentence follows when the quote has one.
    const scores = `Scores the same ${2 * SIDE_ROWS} traces (${SIDE_ROWS} before the change, ${SIDE_ROWS} after) with ${evalName} v1 and ${evalName} v2.`;
    await ui(dialog.getByText(scores, { exact: false })).toBeVisible();
    await testInfo.attach('estimate-dialog', { body: await page.screenshot(), contentType: 'image/png' });
    const rescores = await probe.pg<{ id: string }>(
      'SELECT id::text AS id FROM tracer_why_rescore WHERE explanation_id = $1', [explanationId]);
    expect(rescores).toEqual([]);
    return body.result.quote;
  }, { timeout: 2 * UI_READY });

  const rescoreId = await test.step('UI + API: Re-score starts the run (backend check 4)', async () => {
    const started = armed(page.waitForResponse(r => isRescorePost(r, true), { timeout: UI_READY }));
    await dialog.getByTestId(RESCORE_CONFIRM).click();
    const response = await started;
    const body = await response.json() as Envelope<Started>;
    const sent = response.request().postDataJSON() as Record<string, unknown>;
    await testInfo.attach('start', { contentType: 'application/json', body: JSON.stringify({
      request: sent, status: response.status(), body }) });
    // The run's task is taken first, so the afterEach stops it whatever fails below.
    if (body.result?.id) {
      const tasks = await probe.pg<{ eval_task_id: string | null }>(
        'SELECT eval_task_id::text AS eval_task_id FROM tracer_why_rescore WHERE id = $1', [body.result.id]);
      liveTask = tasks[0]?.eval_task_id ?? undefined;
    }
    expect(sent).toEqual({ explanation_id: explanationId, confirmed_rows: 2 * SIDE_ROWS, confirm: quote.needs_confirm });
    expect(response.status()).toBe(201);
    expect({ status: body.result.status, unit: body.result.unit, old: body.result.old, new: body.result.new,
      rows: body.result.rows }).toEqual({ status: 'running', unit: 'traces',
      old: { label: `${evalName} v1`, version: 1 }, new: { label: `${evalName} v2`, version: 2 },
      rows: { before: SIDE_ROWS, after: SIDE_ROWS } });
    // Rescore.jsx startedText; it hides after a few seconds, so it is read straight away.
    await ui(page.getByText(new RegExp(`^Re-scoring ${2 * SIDE_ROWS} \\w+ with ${evalName} v1 and ${evalName} v2\\.`)))
      .toBeVisible();
    await ui(dialog).toBeHidden();
    return body.result.id;
  }, { timeout: 2 * UI_READY });

  await test.step('storage: PG holds the re-score, its pinned copies and its run (backend check 5)', async () => {
    const rescores = await probe.pg<RescoreRow>(
      `SELECT r.id::text AS id, r.status, r.unit, r.organization_id::text AS organization_id,
         u.email AS created_by, r.custom_eval_config_id::text AS config_id,
         r.old_version_id::text AS old_version_id, r.new_version_id::text AS new_version_id,
         r.old_config_id::text AS old_config_id, r.new_config_id::text AS new_config_id,
         r.eval_task_id::text AS eval_task_id,
         ARRAY(SELECT jsonb_array_elements_text(r.windows #> '{before,row_ids}') ORDER BY 1) AS before_ids,
         ARRAY(SELECT jsonb_array_elements_text(r.windows #> '{after,row_ids}') ORDER BY 1) AS after_ids
       FROM tracer_why_rescore r LEFT JOIN accounts_user u ON u.id = r.created_by_id
       WHERE r.explanation_id = $1 AND r.deleted = false`, [explanationId]);
    await testInfo.attach('pg-rescore', { contentType: 'application/json', body: JSON.stringify(rescores) });
    const before = traces.filter(t => t.passed).map(t => t.traceId).sort();
    const after = traces.filter(t => !t.passed).map(t => t.traceId).sort();
    expect(rescores.map(r => ({ id: r.id, unit: r.unit, organization_id: r.organization_id, created_by: r.created_by,
      config_id: r.config_id, old_version_id: r.old_version_id, new_version_id: r.new_version_id,
      before_ids: r.before_ids, after_ids: r.after_ids })))
      .toEqual([{ id: rescoreId, unit: 'traces', organization_id: actor.organizationId, created_by: actor.email,
        config_id: seeded.configId, old_version_id: seeded.v1, new_version_id: seeded.v2,
        before_ids: before, after_ids: after }]);
    const r = rescores[0];
    // A re-score is running until its run has answered every row; one that failed is quoted here.
    expect(['running', 'completed']).toContain(r.status);
    const copies = await probe.pg<CopyRow>(
      `SELECT id::text AS id, pinned_version_id::text AS pinned_version_id, config #>> '{why_rescore,side}' AS side
         FROM tracer_custom_eval_config WHERE id = ANY($1::uuid[]) ORDER BY side DESC`,
      [[r.old_config_id, r.new_config_id]]);
    expect(copies).toEqual([
      { id: r.old_config_id, pinned_version_id: seeded.v1, side: 'old' },
      { id: r.new_config_id, pinned_version_id: seeded.v2, side: 'new' },
    ]);
    const tasks = await probe.pg<TaskRow>(
      `SELECT t.run_type, t.row_type,
         ARRAY(SELECT jsonb_array_elements_text(t.filters->'instant_config_ids') ORDER BY 1) AS config_ids,
         ARRAY(SELECT jsonb_array_elements_text(t.filters->'instant_ids') ORDER BY 1) AS ids,
         ARRAY(SELECT e.customevalconfig_id::text FROM tracer_eval_task_evals e WHERE e.evaltask_id = t.id ORDER BY 1) AS evals,
         run.rows_requested, run.questions, run.unit
       FROM tracer_eval_task t JOIN tracer_instant_eval_run run ON run.eval_task_id = t.id
       WHERE t.id = $1 AND t.project_id = $2`, [r.eval_task_id, projectId]);
    await testInfo.attach('pg-run', { contentType: 'application/json', body: JSON.stringify(tasks) });
    const pair = [r.old_config_id, r.new_config_id].sort();
    expect(tasks).toEqual([{ run_type: 'historical', row_type: 'traces', config_ids: pair,
      ids: [...before, ...after].sort(), evals: pair, rows_requested: 2 * SIDE_ROWS, questions: QUESTIONS,
      unit: 'traces' }]);
  });

  await test.step('UI: the page reads the re-score back once it started', async () => {
    await ui(page.getByText(FINDINGS, { exact: true })).toBeVisible();
    await testInfo.attach('rescore-started', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: UI_READY });

  await test.step('storage: both versions answer every row and the re-score completes (backend check 6)', async () => {
    // A Temporal eval task reaching a terminal status (POLL.EVAL_RESULT). The run's answers are
    // eval logger rows of its task (instant_eval_rows); rescore_results._status completes the
    // re-score once each row has both versions' answers.
    let last: { status: string; error: string; answers: number; done: number }[] = [];
    try {
      await expect.poll(async () => {
        last = await probe.pg<{ status: string; error: string; answers: number; done: number }>(
          `SELECT t.status, COALESCE(r.error, '') AS error,
             (SELECT count(*)::int FROM tracer_eval_logger l WHERE l.eval_task_id = t.id::text AND l.deleted = false) AS answers,
             (SELECT count(*)::int FROM tracer_eval_logger l WHERE l.eval_task_id = t.id::text AND l.deleted = false
               AND l.status = 'completed' AND l.error = false) AS done
           FROM tracer_why_rescore r JOIN tracer_eval_task t ON t.id = r.eval_task_id WHERE r.id = $1`, [rescoreId]);
        return last.map(row => row.status).join(',');
      }, POLL.EVAL_RESULT).toMatch(/^(completed|failed|paused|deleted)$/);
    } finally {
      await testInfo.attach('rescore-run', { contentType: 'application/json', body: JSON.stringify(last) });
    }
    expect(last).toEqual([{ status: 'completed', error: '', answers: 2 * SIDE_ROWS * QUESTIONS,
      done: 2 * SIDE_ROWS * QUESTIONS }]);
    liveTask = undefined;
  });

  await test.step('UI + API: reopened, the page shows the finished re-score and offers its toggle', async () => {
    // The explanation read the page makes as it loads (why/whyApi.js fetchExplanation), whose
    // rescore is rescore_results.read: completed once both versions answered every row.
    const read = armed(page.waitForResponse(r => {
      const url = new URL(r.url());
      return r.request().method() === 'GET' && fromApi(url) && url.pathname === `${EXPLANATIONS}${explanationId}/`;
    }, { timeout: UI_READY }));
    await page.reload();
    const response = await read;
    const body = await response.json() as Envelope<{ rescore?: { id: string; status: string; answered: number } | null }>;
    await testInfo.attach('detail-rescore', { contentType: 'application/json',
      body: JSON.stringify({ status: response.status(), rescore: body.result?.rescore }) });
    expect(response.status()).toBe(200);
    expect(body.result.rescore).toMatchObject({ id: rescoreId, status: 'completed', answered: 2 * SIDE_ROWS });
    await ui(page.getByText(FINDINGS, { exact: true })).toBeVisible();
    // Rescore.jsx RescoreFindings: the progress line shows only while it runs; the grid once
    // both versions scored the rows.
    await expect(page.getByText(/^Re-scoring: /)).toHaveCount(0);
    await ui(page.getByTestId(RESCORE_GRID)).toBeVisible();
    // whyRescore.js rescoreToggle: once finished, the item toggles the re-scored ruler, checked.
    await page.getByRole('button', { name: MORE_ACTIONS, exact: true }).click();
    await ui(page.getByRole('menuitemcheckbox', { name: RESCORE_ITEM, exact: true })).toHaveAttribute('aria-checked', 'true');
    await testInfo.attach('rescore-finished', { body: await page.screenshot(), contentType: 'image/png' });
    await page.keyboard.press('Escape');
  }, { timeout: 2 * UI_READY });
});
