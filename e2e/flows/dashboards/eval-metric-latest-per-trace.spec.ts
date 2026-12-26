import { request, type Locator } from '@playwright/test';
import { isDeepStrictEqual } from 'node:util';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { captureAnnotationHttp, type Receipt } from '../../lib/annotation-http';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// DASH-E2E-019. A dashboard eval widget counts each trace once per time bucket, at that trace's
// latest successful result in the bucket. One judge template evaluates two traces twice, through two
// eval configs run as two eval tasks in two different UTC minutes. A Table widget at 30 mins and
// Minute shows both minutes: task 1's with both traces passing (1), task 2's with T1 failing and T2
// passing (0.5), and every other minute empty.
//
// Scope: the snapshot version (kept in Redis, outside the API response), the earliest-live-root
// election and the companion preference are not asserted here. The stack has no Redis probe and
// sendTrace sends one root per trace; test_dashboard.py and test_exact_aggregation_contract.py
// cover them.
//
// Fallibility (change one side only, run, read the failure, restore). Each change below fails at the
// check it names:
//  1. Template instructions only: "explanation": "${verdict}-ALTERED saw {{output}}". Check 1 fails:
//     expected "<verdict> saw Pass", received "<verdict>-ALTERED saw Pass".
//  2. Template instructions only: "result": "Pass" in place of "{{output}}". Check 2 fails: task 2's
//     T1 row reads Pass where its input is Fail.
//  3. Input-only SECOND.T2 'Pass' -> 'Fail'. Checks 1-2 follow the inputs and stay green; check 3
//     receives 0 in task 2's minute where it expects 0.5.
//  4. Assertion-only EXPECTED_TILE_CELLS.second '0.50' -> '0.75'. Check 4's toHaveText receives the
//     real tile cell, 0.50.
//  5. Code under test: the eval query in tracer/services/clickhouse/query_builders/dashboard.py
//     elects with LIMIT 1 BY trace alone, without the bucket term. Task 1's minute reads null where
//     check 3 expects 1.

// The judge runs inside the worker container and reaches the gateway over the compose network.
// Address, key and model as in flows/evals/composite-version-set-default.spec.ts
// (docker-compose.distributed.yml AGENTCC_INTERNAL_URL / AGENTCC_INTERNAL_API_KEY).
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';
// Routes and wire bodies as in flows/evals/recalculate-task-result.spec.ts, pinned there from the
// serializers: custom model, create-v2 template, custom eval config, eval task.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const EVAL_CONFIG_CREATE = '/tracer/custom-eval-config/';
const TASK_PATH = '/tracer/eval-task/';
// The eval task covers spans started within an hour either side of its creation (as in EVAL-E2E-015).
const HOUR_MS = 3_600_000;
// Dashboard requests of DashboardsListView, DashboardDetailView and WidgetEditorView, as
// lib/annotation-http captures them.
const DASHBOARDS = '/tracer/dashboard/', METRICS = `${DASHBOARDS}metrics/`, QUERY = `${DASHBOARDS}query/`;
// Each child span carries both inputs. Config A maps the judge's {{output}} to the first and config B
// to the second; one template may back several configs (tracer/views/custom_eval_config.py create,
// tracer/models/custom_eval_config.py: only name + project is unique).
const MAPPED = ['e2e.first', 'e2e.second'] as const;
type TraceKey = 'T1' | 'T2';
type Verdict = 'Pass' | 'Fail';
const TRACE_KEYS: TraceKey[] = ['T1', 'T2'];
// The judge replies with its mapped input as `result` (custom_prompt_evaluator/evaluator.py accepts
// 'Pass' or 'Fail'), so these inputs are the verdicts task 1 and task 2 record per trace.
const FIRST: Record<TraceKey, Verdict> = { T1: 'Pass', T2: 'Pass' };
const SECOND: Record<TraceKey, Verdict> = { T1: 'Fail', T2: 'Pass' };
const INPUTS: [Record<TraceKey, Verdict>, Record<TraceKey, Verdict>] = [FIRST, SECOND];
// WidgetEditorView: DATE_PRESETS (constants.js) labels '30m' as '30 mins' and
// PRESET_DEFAULT_GRANULARITY maps it to 'minute'; query_builders/dashboard.py PRESET_RANGES['30m']
// is 30 minutes and _generate_time_buckets steps one minute.
const PRESET = '30m', PRESET_LABEL = '30 mins', GRANULARITY = 'minute';
const MINUTE_MS = 60_000, WINDOW_MS = 30 * MINUTE_MS;
// Task 1 evaluates 2 spans (~10s on CI); starting within the first 35s of a UTC
// minute still leaves ~25s headroom to keep both results in one minute while
// cutting average wall-clock minute waits before tasks 1 and 2 (MAX_ATTEMPTS = 2
// catches any rare slow-runner rollover cleanly).
const FRESH_MINUTE_MS = 35_000;
// Runner and stack share one clock; the pad covers scheduling slack at a minute boundary.
const CLOCK_PAD_MS = 1_000;
// At most one re-seed: a second attempt with every name minted again.
const MAX_ATTEMPTS = 2;
// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
// eval_expressions.py EVAL_TRUTHY_OUTPUTS. A row passes when eval_score >= 1 or its output is one of
// these (query_builders/dashboard.py eval_pass_expr).
const TRUTHY_OUTPUTS = ['passed', 'pass', 'true', '1'];
// Assertion-only anchors (fallibility): never used by seeding, waits or matchers.
const EXPECTED_SUCCESS_ROWS_PER_TRACE = 2; // one per eval config
const EXPECTED_TASK1_MINUTE_PASS_RATE = 1; // T1 Pass, T2 Pass
const EXPECTED_TASK2_MINUTE_PASS_RATE = 0.5; // T1 Fail, T2 Pass
// Preview cell: an integer as is, any other value toFixed(2) (WidgetEditorView Table cell).
const EXPECTED_PREVIEW_CELLS = { first: '1', second: '0.50' };
// Tile cell: formatValueWithConfig at two decimals (WidgetChart.jsx Table, widgetUtils.js).
const EXPECTED_TILE_CELLS = { first: '1.00', second: '0.50' };

type Created = { result: { id: string } };
type LoggerRow = { observation_span_id: string; status: string; eval_explanation: string | null };
type LedgerPgRow = { log_id: string; config: string; created_us: string };
type Ledger = { log_id: string; trace_id: string; span_id: string; config_id: string; created_us: string };
type LedgerChRow = { log_id: string; eval_trace_id: string; created_us: string; eval_score: number | string; eval_output_str: string };
type Series = { name: string; data: { timestamp: string; value: number | null }[] };
type Metric = { id: string; name: string; unit: string; aggregation: string; query_complete: boolean; query_exact: boolean; series: Series[] };
type QueryResult = { query_complete: boolean; query_exact: boolean; query_refreshing?: boolean; granularity: string;
  time_range: { start: string; end: string }; metrics: Metric[] };
type QueryBody = { result: QueryResult };
type CatalogRow = { property_id: string; name: string; display_name: string; category: string; source: string; output_type: string };
type CatalogBody = { result: { metrics: CatalogRow[] } };
type QueryConfig = { project_ids: unknown[]; time_range: Record<string, unknown>; granularity: string;
  metrics: Record<string, unknown>[]; filters: unknown[]; breakdowns: unknown[] };
type Widget = { id: string; name: string; query_config: QueryConfig; chart_config: { chart_type: string } };
type WidgetRow = { id: string; name: string; dashboard_id: string; query_config: QueryConfig; deleted: boolean };
type DashboardRow = { name: string; workspace_id: string; deleted: boolean };
type Seed = { attempt: number; suffix: string; projectName: string; templateName: string; configNames: string[];
  verdict: string; projectId: string; traces: Record<TraceKey, SeededTrace>; templateId: string; configIds: string[] };
type Run = { taskId: string; rows: Ledger[]; minutes: number[] };

// usage_apicalllog.config is JSON, sometimes stored as a JSON string (as in EVAL-E2E-014).
const parseConfig = (raw: string): Record<string, unknown> => {
  let value: unknown = raw;
  for (let i = 0; i < 3 && typeof value === 'string'; i++) value = JSON.parse(value);
  return value as Record<string, unknown>;
};
const byKey = <T>(key: (row: T) => string) => (a: T, b: T) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0);
const minuteOf = (us: string) => Math.floor(Number(BigInt(us) / 1000n) / MINUTE_MS) * MINUTE_MS;
const iso = (ms: number) => new Date(ms).toISOString();
const sleep = (ms: number) => new Promise<void>(resolve => { setTimeout(resolve, ms); });

// The Table prints each bucket as HH:mm in the browser's zone; UTC keeps it equal to the ledger's minute.
test.use({ timezoneId: 'UTC' });

test('DASH-E2E-019: an eval pass-rate widget counts each trace once per minute, at its latest result in that minute', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DASH-E2E-019', area: 'dashboards',
    userGoal: 'A user who adds a dashboard widget plotting an eval over time sees, in each time bucket, one value per trace: that trace\'s latest successful result in the bucket, so a trace evaluated in two different minutes counts once in each.',
    steps: [
      'seed traces T1 and T2 through the collector into a minted project, each child span carrying two inputs (e2e.first, e2e.second); author a Pass/Fail judge template that replies with its mapped input, and two eval configs on it mapping output to e2e.first and to e2e.second',
      'in the first 10 s of a UTC minute run eval task 1 (first config) and wait for its results; once the clock has passed the minute of its last result, run eval task 2 (second config) and wait; if either task\'s results span two minutes, seed everything again under new names and run both tasks once more',
      'sign in on the sign-in page and click Dashboards in the sidebar',
      'create a dashboard and name it; add a widget and name it; choose Table, 30 mins and Minute',
      'click Select Metric, open Evals, search for the template and pick it (Pass Rate is the default)',
      'read the preview table; Save; read the saved tile; reload and read it again',
    ],
    backendChecks: [
      'each eval task completes; per task, Postgres tracer_eval_logger holds one live completed entry for each trace\'s child span, its explanation naming that task\'s input, and an errored entry for each unmapped root',
      'Postgres usage_apicalllog holds exactly two successful rows per trace for the template, the first config\'s before the second\'s; each task\'s rows share one UTC minute and task 2\'s minute is later; ClickHouse usage_apicalllog FINAL mirrors the same log ids, created_at and eval_trace_id, each row passing or failing as its input says',
      'the saved tracer_dashboardwidget row binds exactly one eval_metric (the template id, source all, pass_rate, PASS_FAIL) at 30m and minute; POST /tracer/dashboard/query/ completes exactly for the preview, the saved tile, the reload and an API re-read, each window holding all four rows, with pass rate 1 in task 1\'s minute, 0.5 in task 2\'s minute and null in every other minute',
      'the preview table and the saved tile, before and after reload, show exactly those values in those minutes and - in every other row, under the column "<template> (pass_rate)"',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Worst-case budgets, in sequence:
  //   2 attempts x (2 x SPAN_VISIBLE 15 + fresh-minute wait 60 + 2 x (EVAL_RESULT 90 + ASYNC_JOB 60)
  //     + wait past task 1's minute 60) = 900
  //   CDC_VISIBLE 180 (the ledger mirror)
  //   4 x ASYNC_JOB 60 (preview, tile, reload and API query reads) = 240
  //   8 x UI_READY 60 (sign-in, sidebar, dashboard, widget setup, metric pick, preview table, save + tile,
  //     reload table) = 480
  //   headroom 30 => 1,830 s.
  // The 30 mins window only has to reach back to the final task 1's rows: from there at most
  // 60 + 150 + 180 + 240 + 480 = 1,110 s pass before the last read.
  test.setTimeout(1_830_000);
  const uiExpect = expect.configure({ timeout: UI_READY });
  const attach = (name: string, body: unknown) =>
    testInfo.attach(name, { contentType: 'application/json', body: JSON.stringify(body, null, 2) });

  await test.step('register the mock-backed judge model once per organization', async () => {
    // The actor is worker-scoped and user_model_id is unique per organization: an earlier flow in this
    // worker may have registered it already (as in EVAL-E2E-024).
    const registered = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_customaimodel WHERE organization_id = $1 AND user_model_id = $2 AND deleted = false',
      [actor.organizationId, JUDGE_MODEL]);
    if (registered.length === 0) {
      await actor.api.post(CUSTOM_MODELS_CREATE, { model_provider: 'openai', model_name: JUDGE_MODEL,
        input_token_cost: 0, output_token_cost: 0, config_json: { key: GATEWAY_INTERNAL_KEY, api_base: GATEWAY_INTERNAL_URL } });
    }
  });

  const seedAttempt = async (attempt: number): Promise<Seed> => {
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const projectName = `e2e-dash19-${suffix}`, templateName = `e2e-dash19-judge-${suffix}`;
    const configNames = [`e2e-dash19-first-${suffix}`, `e2e-dash19-second-${suffix}`];
    // Travels judge prompt -> gateway -> mock -> parsed explanation -> Postgres; exists nowhere else.
    const verdict = `e2e-dash19-verdict-${suffix}`;
    const traces = {} as Record<TraceKey, SeededTrace>;
    const req = await request.newContext();
    try {
      for (const key of TRACE_KEYS) {
        traces[key] = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
          projectName, rootName: `${projectName}-${key}-root`, childName: `${projectName}-${key}-child`,
          childAttributes: { 'fi.span.kind': 'llm', [MAPPED[0]]: FIRST[key], [MAPPED[1]]: SECOND[key] } });
      }
    } finally { await req.dispose(); }
    const traceParams = { t1: traces.T1.traceId, t2: traces.T2.traceId };
    // lib/otlp puts childAttributes on the child only: each root carries neither input.
    const bySpanId = byKey<{ id: string }>(row => row.id);
    const expectedSpans = TRACE_KEYS.flatMap(key => [{ id: traces[key].spanIds[0], first: '', second: '' },
      { id: traces[key].spanIds[1], first: FIRST[key], second: SECOND[key] }]).sort(bySpanId);
    // The collector creates the project row while it handles the send. project_id leads the spans
    // sorting key: with it the FINAL read covers this project, not every project's spans.
    let projectId = '';
    await expect.poll(async () => {
      if (!projectId) {
        const projects = await probe.pg<{ id: string }>(
          'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2', [projectName, actor.organizationId]);
        if (projects.length !== 1) return [];
        projectId = projects[0].id;
      }
      return (await probe.ch<{ id: string; first: string; second: string }>(
        `SELECT id, attrs_string[{a:String}] AS first, attrs_string[{b:String}] AS second
           FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id IN ({t1:String},{t2:String})`,
        { ...traceParams, p: projectId, a: MAPPED[0], b: MAPPED[1] })).sort(bySpanId);
    }, POLL.SPAN_VISIBLE).toEqual(expectedSpans);
    // The widget counts a result only for a live curated trace (query_builders/dashboard.py
    // _visible_trace_keys); the collector writes that row after the spans. The UUID column is
    // selected as is: under the server's prefer_column_name_to_alias=0 an alias named `id` would
    // stand for `id` in WHERE too, turning the UUID match into a String one.
    await expect.poll(async () => (await probe.ch<{ id: string }>(
      'SELECT id FROM traces FINAL WHERE id IN ({t1:UUID},{t2:UUID}) AND project_id = {p:UUID} AND is_deleted = 0',
      { ...traceParams, p: projectId })).map(row => row.id).sort(), POLL.SPAN_VISIBLE)
      .toEqual([traces.T1.traceId, traces.T2.traceId].sort());
    const templateId = (await actor.api.post<Created>(TEMPLATES_CREATE, {
      name: templateName, eval_type: 'llm', model: JUDGE_MODEL, output_type: 'pass_fail', pass_threshold: 0.5,
      instructions: `Reply with exactly this JSON: {"result": "{{output}}", "explanation": "${verdict} saw {{output}}"}`,
    })).result.id;
    const configIds = await Promise.all(MAPPED.map(async (attribute, index) => (await actor.api.post<Created>(EVAL_CONFIG_CREATE, {
      project: projectId, eval_template: templateId, name: configNames[index], model: JUDGE_MODEL,
      mapping: { output: attribute }, config: { mapping: { output: attribute } }, error_localizer: false,
    })).result.id));
    const seed: Seed = { attempt, suffix, projectName, templateName, configNames, verdict, projectId, traces, templateId, configIds };
    await attach(`attempt-${attempt}-seeded-ids`, { ...seed, organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    return seed;
  };

  // Every successful ledger row for the template, oldest first; created_at in exact microseconds.
  const readLedger = async (seed: Seed): Promise<Ledger[]> => (await probe.pg<LedgerPgRow>(
    `SELECT log_id::text AS log_id, config::text AS config,
            (extract(epoch FROM created_at) * 1000000)::bigint::text AS created_us
       FROM usage_apicalllog WHERE source_id = $1 AND deleted = false AND status = 'success'
      ORDER BY created_at, log_id`, [seed.templateId])).map(row => {
    // tracer/utils/eval.py stamps the trace, span and eval config on each row's config.
    const config = parseConfig(row.config);
    return { log_id: row.log_id, trace_id: String(config.trace_id), span_id: String(config.span_id),
      config_id: String(config.custom_eval_config_id), created_us: row.created_us };
  });

  const runTask = async (seed: Seed, task: 0 | 1, previous?: Run): Promise<Run> => {
    if (task === 0) {
      const into = Date.now() % MINUTE_MS;
      if (into >= FRESH_MINUTE_MS) await sleep(MINUTE_MS - into + CLOCK_PAD_MS);
    } else {
      const lastMinute = Math.max(...previous!.rows.map(row => minuteOf(row.created_us)));
      const wait = lastMinute + MINUTE_MS + CLOCK_PAD_MS - Date.now();
      if (wait > 0) await sleep(wait);
    }
    const now = Date.now();
    const taskId = (await actor.api.post<Created>(TASK_PATH, {
      name: `e2e-dash19-task${task + 1}-${seed.suffix}`, project: seed.projectId, evals: [seed.configIds[task]],
      filters: { project_id: seed.projectId, date_range: [iso(now - HOUR_MS), iso(now + HOUR_MS)] },
      run_type: 'historical', row_type: 'spans', spans_limit: 100000, sampling_rate: 100,
    })).result.id;
    await attach(`attempt-${seed.attempt}-task-${task + 1}`, { taskId, createdAt: iso(now) });
    await expect.poll(async () => (await actor.api.get<{ status: string }>(`${TASK_PATH}${taskId}/`)).status,
      { ...POLL.EVAL_RESULT, message: `eval task ${task + 1} completes` }).toBe('completed');

    // Check 1: one live completed entry per child span naming this task's input; the roots lack it.
    const logged = await probe.pg<LoggerRow>(
      `SELECT observation_span_id, status, eval_explanation FROM tracer_eval_logger
        WHERE eval_task_id = $1 AND deleted = false`, [taskId]);
    await attach(`attempt-${seed.attempt}-task-${task + 1}-eval-logger`, logged);
    expect(logged.map(row => [row.observation_span_id, row.status]).sort()).toEqual(TRACE_KEYS.flatMap(key =>
      [[seed.traces[key].spanIds[0], 'errored'], [seed.traces[key].spanIds[1], 'completed']]).sort());
    for (const key of TRACE_KEYS) {
      expect(logged.find(row => row.observation_span_id === seed.traces[key].spanIds[1])!.eval_explanation,
        `task ${task + 1}, ${key}: the explanation names this task's input`).toBe(`${seed.verdict} saw ${INPUTS[task][key]}`);
    }

    // Check 2, per task: one successful ledger row per trace for this task's config (as in EVAL-E2E-014).
    let rows: Ledger[] = [];
    try {
      await expect.poll(async () => {
        rows = (await readLedger(seed)).filter(row => row.config_id === seed.configIds[task]);
        return rows.map(row => `${row.trace_id}/${row.span_id}`).sort();
      }, { ...POLL.ASYNC_JOB, message: `task ${task + 1}: one successful ledger row per trace` })
        .toEqual(TRACE_KEYS.map(key => `${seed.traces[key].traceId}/${seed.traces[key].spanIds[1]}`).sort());
    } finally { await attach(`attempt-${seed.attempt}-task-${task + 1}-ledger`, rows); }
    return { taskId, rows, minutes: [...new Set(rows.map(row => minuteOf(row.created_us)))].sort((a, b) => a - b) };
  };

  let seed: Seed | undefined;
  let runs: Run[] = [];
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    const current = await test.step(`attempt ${attempt}: seed two traces, a judge template and two eval configs`,
      () => seedAttempt(attempt));
    seed = current;
    runs = [];
    for (const task of [0, 1] as const) {
      const run = await test.step(`attempt ${attempt}: eval task ${task + 1}`, () => runTask(current, task, runs[0]));
      runs.push(run);
      if (run.minutes.length !== 1) break;
    }
    const straddled = runs.findIndex(run => run.minutes.length !== 1);
    if (straddled < 0) break;
    const message = `eval task ${straddled + 1}'s ledger rows straddle UTC minutes ${runs[straddled].minutes.map(iso).join(', ')}`;
    await attach(`attempt-${attempt}-straddle`, { message, runs });
    expect(attempt, `${message}, on the re-seeded attempt too`).toBeLessThan(MAX_ATTEMPTS);
  }
  const s = seed!;
  const [first, second] = runs;
  expect(second.minutes[0], `task 2's minute ${iso(second.minutes[0])} follows task 1's ${iso(first.minutes[0])}`)
    .toBeGreaterThan(first.minutes[0]);
  // The two buckets, from the ledger's own created_at (UTC).
  const minutes = { first: first.minutes[0], second: second.minutes[0] };
  await attach('minute-buckets', { first: iso(minutes.first), second: iso(minutes.second) });

  let chRows: LedgerChRow[] = [];
  await test.step('storage lane: two results per trace, one minute per task, mirrored to ClickHouse', async () => {
    const ledger = await readLedger(s);
    await attach('ledger-postgres', ledger);
    const traceIds = TRACE_KEYS.map(key => s.traces[key].traceId);
    expect(ledger.filter(row => !traceIds.includes(row.trace_id))).toEqual([]);
    expect(TRACE_KEYS.map(key => ledger.filter(row => row.trace_id === s.traces[key].traceId).length))
      .toEqual(TRACE_KEYS.map(() => EXPECTED_SUCCESS_ROWS_PER_TRACE));
    // Oldest first: the first config's result, then the second's.
    for (const key of TRACE_KEYS) {
      expect(ledger.filter(row => row.trace_id === s.traces[key].traceId).map(row => row.config_id)).toEqual(s.configIds);
    }
    // The widget reads this ClickHouse mirror and buckets its created_at; FINAL folds the
    // processing -> success versions (as in EVAL-E2E-014). Every browser read starts after this.
    const byLogId = byKey<{ log_id: string }>(row => row.log_id);
    try {
      await expect.poll(async () => {
        chRows = await probe.ch<LedgerChRow>(
          `SELECT toString(log_id) AS log_id, eval_trace_id, toString(toUnixTimestamp64Micro(created_at)) AS created_us,
                  eval_score, eval_output_str
             FROM usage_apicalllog FINAL
            WHERE source_id = {t:String} AND status = 'success' AND deleted = 0 AND _peerdb_is_deleted = 0`,
          { t: s.templateId });
        return chRows.map(({ log_id, eval_trace_id, created_us }) => ({ log_id, eval_trace_id, created_us })).sort(byLogId);
      }, { ...POLL.CDC_VISIBLE, message: 'ClickHouse mirrors the four ledger rows' })
        .toEqual(ledger.map(row => ({ log_id: row.log_id, eval_trace_id: row.trace_id, created_us: row.created_us })).sort(byLogId));
    } finally { await attach('ledger-clickhouse', chRows); }
    const label = (row: Ledger) => ({ trace: TRACE_KEYS.find(key => s.traces[key].traceId === row.trace_id)!,
      task: s.configIds.indexOf(row.config_id) + 1 });
    const passed = (row: LedgerChRow) => Number(row.eval_score) >= 1 || TRUTHY_OUTPUTS.includes(row.eval_output_str.toLowerCase());
    expect(ledger.map(row => ({ ...label(row), verdict: passed(chRows.find(ch => ch.log_id === row.log_id)!) ? 'Pass' : 'Fail' })))
      .toEqual(ledger.map(row => ({ ...label(row), verdict: INPUTS[label(row).task - 1][label(row).trace] })));
  });

  // Check 3 for one response: exact, a 30-minute window holding every ledger row, one value per minute.
  const expectSeries = (result: QueryResult): number[] => {
    expect(result).toMatchObject({ query_complete: true, query_exact: true, granularity: GRANULARITY });
    const from = Date.parse(result.time_range.start), to = Date.parse(result.time_range.end);
    expect(to - from).toBe(WINDOW_MS);
    for (const row of chRows) {
      const at = Number(BigInt(row.created_us) / 1000n);
      expect(at >= from && at < to, `ledger row at ${iso(at)} inside [${result.time_range.start}, ${result.time_range.end})`).toBe(true);
    }
    // _generate_time_buckets: from the window start's minute through its end, one per minute.
    const buckets: number[] = [];
    for (let bucket = Math.floor(from / MINUTE_MS) * MINUTE_MS; bucket <= to; bucket += MINUTE_MS) buckets.push(bucket);
    expect(result.metrics.map(({ id, name, unit, aggregation }) => ({ id, name, unit, aggregation })))
      .toEqual([{ id: s.templateId, name: s.templateName, unit: '', aggregation: 'pass_rate' }]);
    const [metric] = result.metrics;
    expect(metric).toMatchObject({ query_complete: true, query_exact: true });
    expect(metric).not.toHaveProperty('error');
    expect(metric.series.map(series => series.name)).toEqual(['total']);
    expect(metric.series[0].data.map(point => Date.parse(point.timestamp))).toEqual(buckets);
    expect(metric.series[0].data.map(point => point.value)).toEqual(buckets.map(bucket => bucket === minutes.first
      ? EXPECTED_TASK1_MINUTE_PASS_RATE : bucket === minutes.second ? EXPECTED_TASK2_MINUTE_PASS_RATE : null));
    return buckets;
  };
  // Check 4 for one table: WidgetEditorView and WidgetChart print the bucket as HH:mm, the series as
  // "<name> (<aggregation>)" (widgetUtils.js getDashboardMetricSeriesState) and an empty bucket as '-'.
  const assertTable = async (table: Locator, buckets: number[], cells: { first: string; second: string }) => {
    await uiExpect(table).toBeVisible();
    await uiExpect(table.locator('thead th')).toHaveText(['Time', `${s.templateName} (pass_rate)`]);
    await uiExpect(table.locator('tbody tr')).toHaveCount(buckets.length);
    await uiExpect(table.locator('tbody tr td:first-child')).toHaveText(buckets.map(bucket => iso(bucket).slice(11, 16)));
    await uiExpect(table.locator('tbody tr td:nth-child(2)')).toHaveText(buckets.map(bucket =>
      bucket === minutes.first ? cells.first : bucket === minutes.second ? cells.second : '-'));
  };

  const http = captureAnnotationHttp([page], E2E.apiUrl, attach);
  const ok = (r: Receipt<unknown>) => r.settled && !r.error && r.status === 200;
  const aborted = (r: Receipt<unknown>) => r.settled && r.error === 'request_failed' && r.status === 0;
  // The latest settled 200 that matches and whose body is done. A client abort counts only when a
  // later matching 200 follows; any other failure is reported (as in DASH-E2E-010's readNative).
  const settled = async <T>(label: string, match: (r: Receipt<unknown>) => boolean,
    done: (body: T | undefined) => boolean = () => true, timeout = UI_READY): Promise<Receipt<T>> => {
    let chosen: Receipt<T> | undefined;
    await expect.poll(() => {
      const rows = http.receipts.filter(match);
      const failed = rows.find((r, index) => r.settled && !ok(r) && !(aborted(r) && rows.slice(index + 1).some(ok)));
      if (failed) return `${failed.method} ${failed.path}: status ${failed.status} ${failed.error ?? ''}`;
      chosen = rows.filter(r => ok(r) && done(r.body as T | undefined)).at(-1) as Receipt<T> | undefined;
      return chosen ? 'settled' : 'waiting';
    }, { timeout, message: `${label}: a settled matching 200` }).toBe('settled');
    await attach(label, chosen);
    return chosen!;
  };
  // preset-burst-requests.spec.ts isExact: complete, exact and not refreshing.
  const isExact = (body: QueryBody | undefined) => body?.result?.query_complete === true
    && body.result.query_exact === true && body.result.query_refreshing !== true;
  const queriesTemplate = (input: Record<string, unknown>) =>
    (input.metrics as { name?: unknown }[] | undefined)?.[0]?.name === s.templateId;
  const dashboardName = `e2e-dash19-${s.suffix}-dashboard`, widgetName = `e2e-dash19-${s.suffix}-widget`;
  let dashboardId = '', pickedAt = 0;
  let catalogRow: CatalogRow | undefined, previewConfig: QueryConfig | undefined, widget: Widget | undefined;

  try {
    // signInThroughPage carries its own UI_READY wait and names the page it is stuck on.
    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor);
    });

    await test.step('open Dashboards from the sidebar', async () => {
      const link = page.getByRole('navigation').getByRole('link', { name: 'Dashboards', exact: true });
      await uiExpect(link).toBeVisible();
      await link.click();
      await uiExpect(page).toHaveURL(/\/dashboard\/dashboards$/);
    }, { timeout: UI_READY });

    await test.step('create a dashboard and name it', async () => {
      const since = Date.now();
      await page.getByRole('button', { name: /^create dashboard$/i }).click();
      const created = await settled<Created>('dashboard-create',
        r => r.path === DASHBOARDS && r.method === 'POST' && r.startedAt >= since);
      dashboardId = created.body!.result.id;
      expect(dashboardId).toMatch(/^[0-9a-f-]{36}$/);
      await uiExpect(page).toHaveURL(new RegExp(`/dashboard/dashboards/${dashboardId}$`));
      await page.getByRole('heading', { name: 'Untitled', exact: true }).click();
      await page.getByPlaceholder('Untitled Dashboard').fill(dashboardName);
      const renamedSince = Date.now();
      await page.getByPlaceholder('Untitled Dashboard').press('Enter');
      const renamed = await settled<unknown>('dashboard-rename', r => r.path === `${DASHBOARDS}${dashboardId}/`
        && ['PATCH', 'PUT'].includes(r.method) && r.startedAt >= renamedSince);
      expect(renamed.input).toMatchObject({ name: dashboardName });
      await attach('dashboard', { dashboardId, dashboardName, widgetName });
    }, { timeout: UI_READY });

    await test.step('add a widget, name it, and choose Table, 30 mins and Minute', async () => {
      await page.getByTestId('empty-dashboard-custom-chart-card').click();
      await page.getByText('Untitled widget', { exact: true }).click();
      await page.getByPlaceholder('Untitled widget').fill(widgetName);
      await page.getByPlaceholder('Untitled widget').press('Enter');
      await page.getByRole('combobox').filter({ hasText: 'Line' }).click();
      await page.getByRole('option', { name: 'Table', exact: true }).click();
      await page.getByText(PRESET_LABEL, { exact: true }).click();
      // The preset sets Minute itself (PRESET_DEFAULT_GRANULARITY); choosing it again keeps the step explicit.
      const granularity = page.getByRole('combobox').filter({ hasText: 'Minute' });
      await uiExpect(granularity).toBeVisible();
      await granularity.click();
      await page.getByRole('option', { name: 'Minute', exact: true }).click();
      await uiExpect(page.getByRole('combobox').filter({ hasText: 'Table' })).toBeVisible();
      await uiExpect(granularity).toBeVisible();
    }, { timeout: UI_READY });

    await test.step('Select Metric, open Evals, search for the template and pick it', async () => {
      await page.getByText('Select Metric', { exact: true }).click();
      // WidgetEditorView METRIC_CATEGORIES 'Evals'; its count label is the category's hook.
      await page.getByLabel(/^Evals property count: /).locator('..').getByText('Evals', { exact: true }).click();
      const since = Date.now();
      await page.getByPlaceholder('Search metrics...').fill(s.templateName);
      const catalog = await settled<CatalogBody>('catalog-search', r => r.path === METRICS && r.method === 'POST'
        && r.startedAt >= since && r.input.search === s.templateName);
      // source_adapters.py _eval_definition: the template is one source-'all' row named by its id.
      const rows = catalog.body!.result.metrics;
      expect(rows.map(row => row.name)).toEqual([s.templateId]);
      expect(rows[0]).toMatchObject({ name: s.templateId, display_name: s.templateName, category: 'eval_metric',
        source: 'all', output_type: 'PASS_FAIL' });
      catalogRow = rows[0];
      // WidgetCatalogOption: "<name> (<output>, <source>)", PASS_FAIL as P/F and 'all' as All sources.
      const option = page.getByRole('button', { name: `${s.templateName} (P/F, All sources)`, exact: true });
      await uiExpect(option).toBeVisible();
      pickedAt = Date.now();
      await option.click();
    }, { timeout: UI_READY });

    await test.step('preview: the query completes exactly and the table shows one value per trace per minute', async () => {
      const preview = await settled<QueryBody>('preview-query', r => r.path === QUERY && r.method === 'POST'
        && r.startedAt >= pickedAt && queriesTemplate(r.input), isExact, POLL.ASYNC_JOB.timeout);
      // WidgetEditorView buildQueryConfig / buildMetricPayload; Pass Rate is PASS_FAIL's default aggregation.
      const config = preview.input as QueryConfig;
      previewConfig = config;
      expect(Object.keys(config).sort()).toEqual(['breakdowns', 'filters', 'granularity', 'metrics', 'project_ids', 'time_range']);
      expect(config).toMatchObject({ project_ids: [], granularity: GRANULARITY, filters: [], breakdowns: [] });
      expect(config.time_range).toEqual({ preset: PRESET });
      expect(config.metrics).toHaveLength(1);
      expect(config.metrics[0]).toMatchObject({ id: s.templateId, name: s.templateId, property_id: catalogRow!.property_id,
        display_name: s.templateName, type: 'eval_metric', source: 'all', aggregation: 'pass_rate', output_type: 'PASS_FAIL' });
      const buckets = expectSeries(preview.body!.result);
      await assertTable(page.getByRole('table'), buckets, EXPECTED_PREVIEW_CELLS);
      await testInfo.attach('preview-table', { contentType: 'image/png', body: await page.screenshot() });
    }, { timeout: POLL.ASYNC_JOB.timeout + UI_READY });

    await test.step('save: the saved row binds the eval metric and the tile shows the same values', async () => {
      const since = Date.now();
      await page.getByRole('button', { name: 'Save', exact: true }).click();
      const saved = await settled<{ result: Widget }>('widget-save', r => r.path === `${DASHBOARDS}${dashboardId}/widgets/`
        && r.method === 'POST' && r.startedAt >= since);
      expect(saved.input.name).toBe(widgetName);
      expect(saved.input.query_config).toEqual(previewConfig);
      expect((saved.input.chart_config as { chart_type?: unknown }).chart_type).toBe('table');
      const result = saved.body!.result;
      widget = result;
      expect(result.id).toMatch(/^[0-9a-f-]{36}$/);
      expect(result).toMatchObject({ name: widgetName, query_config: previewConfig });
      const rows = await probe.pg<WidgetRow>(
        `SELECT id::text AS id, name, dashboard_id::text AS dashboard_id, query_config, deleted
           FROM tracer_dashboardwidget WHERE dashboard_id = $1 ORDER BY id`, [dashboardId]);
      const dashboards = await probe.pg<DashboardRow>(
        'SELECT name, workspace_id::text AS workspace_id, deleted FROM tracer_dashboard WHERE id = $1', [dashboardId]);
      await attach('saved-widget-row', { rows, dashboards });
      expect(rows).toEqual([{ id: result.id, name: widgetName, dashboard_id: dashboardId, query_config: previewConfig, deleted: false }]);
      expect(dashboards).toEqual([{ name: dashboardName, workspace_id: actor.workspaceId, deleted: false }]);
      await uiExpect(page).toHaveURL(new RegExp(`/dashboard/dashboards/${dashboardId}$`));
      const tile = await settled<QueryBody>('tile-query', r => r.path === QUERY && r.method === 'POST'
        && r.startedAt >= since && isDeepStrictEqual(r.input, previewConfig), isExact, POLL.ASYNC_JOB.timeout);
      const buckets = expectSeries(tile.body!.result);
      await assertTable(page.locator(`[data-widget-id="${result.id}"]`).getByRole('table'), buckets, EXPECTED_TILE_CELLS);
      await testInfo.attach('saved-tile', { contentType: 'image/png', body: await page.screenshot() });
    }, { timeout: POLL.ASYNC_JOB.timeout + UI_READY });

    await test.step('reload: the saved tile reads the same values again', async () => {
      const since = Date.now();
      await page.reload({ waitUntil: 'domcontentloaded' });
      const reloaded = await settled<QueryBody>('reload-query', r => r.path === QUERY && r.method === 'POST'
        && r.startedAt >= since && isDeepStrictEqual(r.input, previewConfig), isExact, POLL.ASYNC_JOB.timeout);
      const buckets = expectSeries(reloaded.body!.result);
      await assertTable(page.locator(`[data-widget-id="${widget!.id}"]`).getByRole('table'), buckets, EXPECTED_TILE_CELLS);
      await testInfo.attach('reloaded-tile', { contentType: 'image/png', body: await page.screenshot() });
    }, { timeout: POLL.ASYNC_JOB.timeout + UI_READY });

    await test.step('API lane: the saved config read again completes with the same values', async () => {
      let result: QueryResult | undefined;
      await expect.poll(async () => {
        result = (await actor.api.post<QueryBody>(QUERY, widget!.query_config)).result;
        return isExact({ result });
      }, { ...POLL.ASYNC_JOB, message: 'the API re-read of the saved config completes exactly' }).toBe(true);
      await attach('api-query', result);
      expectSeries(result!);
    }, { timeout: POLL.ASYNC_JOB.timeout + UI_READY });
  } finally {
    http.stop();
    await Promise.all([...http.pending]);
    await attach('dashboard-requests', http.receipts.map(({ body, ...head }) => head));
  }
});
