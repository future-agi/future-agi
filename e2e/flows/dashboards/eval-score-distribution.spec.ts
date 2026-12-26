import { request, type Locator, type Response } from '@playwright/test';
import { test, expect } from '../../lib/mock-model-fixtures';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Scope: four numeric scores and one evaluation whose judge answer is not a number.
// No product path was found on this stack that writes a success ledger row without a
// numeric score, so the unscored note is asserted absent here; its presence is covered by
// frontend/src/sections/dashboards/__tests__/WidgetChart.test.jsx:2112-2167 and
// futureagi/tracer/tests/test_dashboard_eval_distribution.py.

// Scores below 1 and an errored evaluation can dispatch eval clustering: opt in to the
// attested background routing (flows/observe/eval-count-tiles.spec.ts:8-9,
// flows/evals/catalog-result-types.spec.ts:13).
test.use({ evalBackground: true });

// Eval setup writes, bodies as EVAL-E2E-003 sends them (flows/evals/catalog-result-types.spec.ts:
// 17-19, :244-262, :327-332); model_hub/serializers/contracts.py:2515-2548.
const TEMPLATES = '/model-hub/eval-templates/';
const CONFIGS = '/tracer/custom-eval-config/';
const TASKS = '/tracer/eval-task/';
// Dashboard create, rename, widget save, and the query that both the editor preview and the
// saved tile POST (flows/dashboards/trace-numeric-annotation-widget.spec.ts:14-15, :566-577,
// :645-646; frontend/src/hooks/useDashboards.js:819-820, :907-927; futureagi/tracer/urls.py:477).
const DASHBOARDS = '/tracer/dashboard/';
const QUERY = `${DASHBOARDS}query/`;
// README "Writing a flow": one browser action's first-paint budget
// (flows/observe/trace-ingestion.spec.ts:16).
const UI_READY = 60_000;

// ---- Inputs: fed to producers, locators and request matchers only. ----------------------
// Each child span's mapped answer. The judge prompt renders it as {"result": <answer>} and
// the mock echoes it (e2e/stack/mock-llm/server.mjs; recipe at
// flows/evals/catalog-result-types.spec.ts:244). The last one is a JSON string: the
// percentage judge rejects it (futureagi/agentic_eval/core_evals/fi_evals/llm/
// custom_prompt_evaluator/evaluator.py:318-331, :764-780), so its ledger row ends
// status=error (futureagi/tracer/utils/eval.py:2026-2037), as EVAL-E2E-003's invalid
// score input does (flows/evals/catalog-result-types.spec.ts:178).
const ANSWERS = ['0.2', '0.42', '0.42', '0.7', '"not-a-number"'];
// Ledger statuses that end an evaluation (futureagi/tfc/constants/api_calls.py:68-69;
// tracer/utils/eval.py:1970, :2031). Poll-state matcher, not an expectation.
const TERMINAL_LEDGER_STATUSES = ['success', 'error'];
// The editor's time preset control (flows/dashboards/trace-numeric-annotation-widget.spec.ts:582).
const TIME_PRESET = '7D';
// Metric picker: the Evals category (frontend/src/sections/dashboards/WidgetEditorView.jsx:
// 316-319, count label at :8127) and the search box (WidgetEditorView.jsx:8018).
const EVALS_CATEGORY = 'Evals';
const METRIC_SEARCH = 'Search metrics...';
// Chart type select: its whole text is the current type's label (WidgetEditorView.jsx:
// 5138-5148; __tests__/WidgetEditorDistribution.test.jsx:168-171), Line by default
// (WidgetEditorView.jsx:229; trace-numeric-annotation-widget.spec.ts:581). Anchored, because
// the type is switched after a metric is picked.
const LINE_CHART_TYPE = /^Line$/;
const DISTRIBUTION_OPTION = 'Distribution'; // WidgetEditorView.jsx:283.
// Matcher only: the mode a distribution preview and tile request carry
// (frontend/src/sections/dashboards/widgetUtils.js:8, :45-55).
const DISTRIBUTION_MODE = 'distribution';

// ---- ASSERTION ONLY: never fed to a producer, locator or request matcher. -----------------
// A one-sided fallibility proof edits an input above or one of these, never both.
// Check 1, per seeded trace in ANSWERS order. A success stores {"output": result.value}
// (tracer/utils/eval.py:236-247, :1961-1971); the judge raise stores output null (:2033-2035).
const EXPECTED_LEDGER = [
  { status: 'success', output: 0.2 },
  { status: 'success', output: 0.42 },
  { status: 'success', output: 0.42 },
  { status: 'success', output: 0.7 },
  { status: 'error', output: null },
];
const EXPECTED_LEDGER_SOURCE = 'tracer'; // tracer/utils/eval.py:1886 (config) and :1903 (row).
// Check 2 and the UI. The scores span 0.2..0.7 (futureagi/tracer/services/clickhouse/
// query_builders/dashboard.py:450-451, :3294); edge i = (low*(10-i) + high*i)/10
// (query_builders/dashboard.py:426-429, :441-444), so 0.42 reaches edge 0.4 but not 0.45
// (bucket 4) and 0.7 sits in the closed last bucket (query_builders/dashboard.py:436-438).
const EXPECTED_EDGES = [0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7];
const EXPECTED_COUNTS = [1, 0, 0, 0, 2, 0, 0, 0, 0, 1];
// Only success rows are read (query_builders/dashboard.py:2107, :2123); the unscored count
// is bucket -1 alone (query_builders/dashboard.py:3317).
const EXPECTED_UNSCORED = 0;
const EXPECTED_AGGREGATION = 'count'; // query_builders/dashboard.py:3312; widgetUtils.js:51-54.
const EXPECTED_QUERY_MODE = 'distribution'; // widgetUtils.js:50.
// A template row's catalog source is "all" (property_catalog/source_adapters.py:544, :584),
// labelled "All sources" in the picker (WidgetEditorView.jsx:495); seen on the green runs.
const EXPECTED_METRIC_SOURCE = 'all';
const METRIC_SOURCE_LABEL = 'All sources';
const EXPECTED_CHART_TYPE = 'distribution'; // futureagi/tracer/serializers/dashboard.py:427; WidgetEditorDistribution.test.jsx:189.
const EXPECTED_TIME_RANGE = { preset: '7D' }; // frontend/src/sections/dashboards/dashboardDateRange.js:75-82.
// Bucket labels: three decimals at width 0.05, joined by an en dash (widgetUtils.js:59-81).
const EXPECTED_RANGES = ['0.2–0.25', '0.25–0.3', '0.3–0.35', '0.35–0.4', '0.4–0.45',
  '0.45–0.5', '0.5–0.55', '0.55–0.6', '0.6–0.65', '0.65–0.7'];
// Must be absent: the unscored note and the no-numeric-scores text
// (widgetUtils.js:90-96; frontend/src/sections/dashboards/WidgetScoreDistribution.jsx:13, :165-172;
// the same regex as WidgetChart.test.jsx:2167).
const UNSCORED_NOTE = /without a numeric score/;
const NO_NUMERIC_SCORES = 'No numeric scores in this period.';
// The histogram's text alternative (WidgetScoreDistribution.jsx:16-24, :146-148) over the
// series name "<metric name> (<aggregation>)" (widgetUtils.js:155-156; the same shape as
// WidgetChart.test.jsx:2122, :2137-2139); the metric name is the request's display_name
// (query_builders/dashboard.py:3127-3131).
const expectedHistogramName = (metricName: string) =>
  `${metricName} (${EXPECTED_AGGREGATION}) score distribution: ${EXPECTED_RANGES.map((range, i) =>
    `${range}, ${EXPECTED_COUNTS[i]} ${EXPECTED_COUNTS[i] === 1 ? 'evaluation' : 'evaluations'}`).join('; ')}`;

type Created = { result: { id: string } };
type Metric = Record<string, unknown>;
type QueryConfig = { project_ids: string[]; time_range: Record<string, unknown>; query_mode?: string;
  granularity?: string; metrics: Metric[]; filters: unknown[]; breakdowns: unknown[] };
type ChartConfig = { chart_type: string; [key: string]: unknown };
// query_builders/dashboard.py:3283-3332; views/dashboard.py:6865-6905;
// serializers/dashboard.py:754-759, :772-819.
type Point = { bucket_start: number; bucket_end: number; value: number | null };
type DistributionMetric = { id: string; name: string; aggregation: string; unit: string;
  series_total: number; series_truncated: boolean; unscored_count: number; error?: unknown;
  series: { name: string; data: Point[] }[] };
type QueryEnvelope = { result: { query_complete: boolean; query_exact?: boolean; metrics: DistributionMetric[] } };
type QueryReceipt = { at: number; status: number; request: QueryConfig | null; body: QueryEnvelope | null;
  bodyError?: string };
// GET .../widgets/{id}/ returns the widget unwrapped (flows/dashboards/widget-y-axis.spec.ts:386-387).
type WidgetDetail = { id: string; name: string; query_config: QueryConfig; chart_config: ChartConfig };
type WidgetRow = { id: string; name: string; dashboard_id: string; query_config: QueryConfig;
  chart_config: ChartConfig; deleted: boolean };
type DashboardRow = { id: string; name: string; workspace_id: string; deleted: boolean };
type ProjectRow = { id: string; organization_id: string; workspace_id: string };
// usage_apicalllog: futureagi/ee/usage/models/usage.py:474-500.
type LedgerRow = { log_id: string; status: string; source: string | null; organization_id: string; config: string };
// Materialized columns are named explicitly (futureagi/tracer/services/clickhouse/schema.py:1774-1777).
type ChLedgerRow = { log_id: string; status: string; eval_trace_id: string; eval_score: number; eval_output_str: string };

// The ledger config is JSON, sometimes stored as a JSON string
// (flows/evals/eval-log-source-navigation.spec.ts:39-44).
const parseConfig = (raw: string): Record<string, unknown> => {
  let value: unknown = raw;
  for (let i = 0; i < 3 && typeof value === 'string'; i++) value = JSON.parse(value);
  return value as Record<string, unknown>;
};
// Stamps from tracer/utils/eval.py:1877-1887; output from :236-247 or :2033-2035.
const ledgerFact = (row: LedgerRow) => {
  const config = parseConfig(row.config);
  const output = config.output as { output?: unknown; reason?: unknown } | undefined;
  return {
    log_id: row.log_id, status: row.status, source: row.source, organization_id: row.organization_id,
    config_source: config.source, project_id: config.project_id, trace_id: config.trace_id, span_id: config.span_id,
    output: output === undefined ? 'no output written' : output.output,
    reason: row.status === 'success' && output !== undefined ? output.reason : null,
  };
};
type LedgerFact = ReturnType<typeof ledgerFact>;
// StateProbe.ch binds scalars only: one named parameter per id, never an interpolated value
// (flows/evals/catalog-result-types.spec.ts:104-110).
const bindings = (ids: string[], type: 'String' | 'UUID') => ({
  sql: ids.map((_, i) => `{id${i}:${type}}`).join(', '),
  params: Object.fromEntries(ids.map((id, i) => [`id${i}`, id])),
});
const sortedBy = <T>(rows: T[], key: (row: T) => string) => [...rows].sort((a, b) => key(a).localeCompare(key(b)));
const escapeRegExp = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
// One drawn bar per bucket carrying its value in `val` (flows/dashboards/widget-y-axis.spec.ts:
// 288, :304-314); animations are off (WidgetScoreDistribution.jsx:77). A missing `val` reads
// as null, never 0. Zero-count buckets draw a path with val="0" (seen on the green runs
// 48495628083 and 48495669982), so the bar values assertion pins all ten buckets.
const barValues = async (histogram: Locator) => (await histogram
  .locator('.apexcharts-series path.apexcharts-bar-area')
  .evaluateAll(nodes => nodes.map(node => node.getAttribute('val'))))
  .map(val => (val === null ? null : Number(val)));

test('DASH-E2E-021: a Distribution widget buckets one trace eval by score and counts an errored evaluation nowhere', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DASH-E2E-021', area: 'dashboards',
    userGoal: 'A user adds a Distribution widget for a numeric trace eval and sees how many evaluations fall in each of ten equal score ranges, in the editor preview and on the saved dashboard; an evaluation that errored is counted nowhere.',
    steps: [
      'Send five single-trace OTLP exports into one project. Each child span carries its own answer (`0.2`, `0.42`, `0.42`, `0.7`, `"not-a-number"`) and its own marker.',
      'Create a `percentage` eval template that echoes the answer, bind it to the project, and run one historical eval task over the five child spans.',
      'Open Dashboards, create a dashboard and name it.',
      'Add a widget, name it, choose 7D, and pick the eval under Evals in the metric picker.',
      'Switch the chart type to Distribution and read the preview histogram.',
      'Save the widget and read the saved tile.',
      'Reload the dashboard and read the tile again.',
    ],
    backendChecks: [
      'the five evaluations reach the usage ledger, in Postgres and in ClickHouse `usage_apicalllog` FINAL, as four success rows with outputs 0.2, 0.42, 0.42 and 0.7 and one error row, each stamped source tracer, this project and its own trace',
      'POST `/tracer/dashboard/query/` with the editor\'s own distribution body returns one metric with ten contiguous buckets from 0.2 to 0.7, counts 1,0,0,0,2,0,0,0,0,1, and unscored_count 0',
      'the saved widget persists chart_type distribution with the distribution query_config it previewed (query_mode distribution, one counted eval metric), in tracer_dashboardwidget and its detail GET',
    ],
  }),
}, async ({ page, actor, probe, mockModel }, testInfo) => {
  test.setTimeout(900_000);
  // 2×SPAN_VISIBLE 30 (spans, curated traces) + EVAL_RESULT 90 (task) + ASYNC_JOB 60 (Postgres
  // ledger) + CDC_VISIBLE 180 (ledger mirror) + 6×UI_READY 360 + ASYNC_JOB 60 (query replay)
  // + 120 headroom (creates, mockModel.assertReady, row and detail reads) = 900 s.
  page.setDefaultTimeout(UI_READY);
  const uiExpect = expect.configure({ timeout: UI_READY });
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const prefix = `e2e-dash19-${suffix}`;
  const projectName = prefix;
  const templateName = `${prefix}-score`;
  // Distinct from the template name, so the picker search can only reach the template row.
  const configName = `${prefix}-binding`;
  const taskName = `${prefix}-task`;
  const dashboardName = `${prefix}-dashboard`;
  const widgetName = `${prefix}-widget`;
  // Exists nowhere else: finding it in a ledger reason proves the mock judge produced the row.
  const verdict = `e2e-dash19-verdict-${suffix}`;
  // One per span, so the two 0.42 inputs are two evaluations, not a cache no-op
  // (flows/observe/eval-count-tiles.spec.ts:180-181).
  const markers = ANSWERS.map((_, i) => `${prefix}-m${i}`);
  const instructions = `Reply with exactly this JSON: {"result": {{answer}}, "explanation": "${verdict} saw {{marker}}"}`;
  const mapping = { answer: 'dist_answer', marker: 'dist_marker' };
  const attach = (name: string, value: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(value, null, 2) });
  const apiOrigin = new URL(E2E.apiUrl).origin;
  const apiPath = (response: Response) => {
    const url = new URL(response.url());
    return url.origin === apiOrigin ? url.pathname : '';
  };
  const seeds: SeededTrace[] = [];
  let projectId = '', templateId = '', configId = '', taskId = '', dashboardId = '', widgetId = '';
  let pgFacts: LedgerFact[] = [];
  let previewBody: QueryConfig | undefined;
  let savedChartConfig: ChartConfig | undefined;

  // Every dashboard query the page sends, with its body, for matching and for the report.
  const queryReceipts: QueryReceipt[] = [];
  const replays: { request: QueryConfig; response: QueryEnvelope }[] = [];
  const onResponse = async (response: Response) => {
    if (apiPath(response) !== QUERY || response.request().method() !== 'POST') return;
    const receipt: QueryReceipt = { at: Date.now(), status: response.status(), request: null, body: null };
    queryReceipts.push(receipt);
    try { receipt.request = response.request().postDataJSON() as QueryConfig; } catch { receipt.bodyError = 'request body is not JSON'; }
    try { receipt.body = await response.json() as QueryEnvelope; } catch (error) { receipt.bodyError = String(error); }
  };
  // The first distribution query answered after `since` that completed or failed. A pending
  // payload (views/dashboard.py:1409-1415, :6509-6530) is polled through, as the page does.
  const distributionReceipt = async (since: number, label: string) => {
    const pick = () => queryReceipts.find(r => r.at >= since && r.request?.query_mode === DISTRIBUTION_MODE
      && (r.status !== 200 || r.body?.result?.query_complete === true));
    await expect.poll(() => Boolean(pick()), { timeout: UI_READY,
      message: `${label}: a completed POST ${QUERY} in distribution mode` }).toBe(true);
    const receipt = pick()!;
    await attach(`${label}-query`, receipt);
    expect(receipt.status, `${label}: HTTP status`).toBe(200);
    return receipt;
  };
  // The body the editor sent. Pinned from WidgetEditorView.jsx:3150-3168, :3236-3253 and
  // widgetUtils.js:45-55, as WidgetEditorDistribution.test.jsx:73-103 expects it.
  const assertPreviewBody = (body: QueryConfig) => {
    const { metrics, ...rest } = body;
    // No granularity: a histogram is not split over time (widgetUtils.js:43-48).
    expect(rest, 'preview body: query shape').toEqual({ project_ids: [], time_range: EXPECTED_TIME_RANGE,
      query_mode: EXPECTED_QUERY_MODE, filters: [], breakdowns: [] });
    expect(metrics, 'preview body: one metric').toHaveLength(1);
    // The serializer bounds the source (serializers/dashboard.py:615-632). No config_id is sent
    // for a template row (seen on the green runs); a stray one would move every count below.
    expect(metrics[0], 'preview body: the picked eval').toEqual({ id: templateId, name: templateId,
      property_id: `eval_template:${templateId}`, display_name: templateName, type: 'eval_metric',
      source: EXPECTED_METRIC_SOURCE, aggregation: EXPECTED_AGGREGATION, output_type: 'SCORE' });
    expect(metrics[0], 'preview body: no config_id').not.toHaveProperty('config_id');
    return { source: metrics[0].source };
  };
  const checkDistribution = (body: QueryEnvelope, label: string) => {
    expect(body.result, `${label}: read state`).toMatchObject({ query_complete: true, query_exact: true });
    expect(body.result.metrics.map(({ id, name, aggregation, unit, series_total, series_truncated }) =>
      ({ id, name, aggregation, unit, series_total, series_truncated })), `${label}: one metric`).toEqual([
      { id: templateId, name: templateName, aggregation: EXPECTED_AGGREGATION, unit: '', series_total: 1, series_truncated: false }]);
    const [metric] = body.result.metrics;
    expect(metric, `${label}: metric error`).not.toHaveProperty('error');
    expect(metric.series.map(series => series.name), `${label}: series`).toEqual(['total']);
    const data = metric.series[0].data;
    // Counts before any edge: an empty window returns data [] (query_builders/dashboard.py:3292-3308).
    expect(data.map(point => point.value), `${label}: bucket counts`).toEqual(EXPECTED_COUNTS);
    expect(metric.unscored_count, `${label}: unscored_count`).toBe(EXPECTED_UNSCORED);
    // The outer edges are the min and max scores; interior edges come back unrounded
    // (query_builders/dashboard.py:3295-3300) and neighbouring buckets share one edge.
    expect(data[0].bucket_start, `${label}: lowest edge`).toBe(EXPECTED_EDGES[0]);
    expect(data[data.length - 1].bucket_end, `${label}: highest edge`).toBe(EXPECTED_EDGES[EXPECTED_EDGES.length - 1]);
    for (const [i, point] of data.entries()) {
      expect(point.bucket_start, `${label}: bucket ${i} start`).toBeCloseTo(EXPECTED_EDGES[i], 9);
      expect(point.bucket_end, `${label}: bucket ${i} end`).toBeCloseTo(EXPECTED_EDGES[i + 1], 9);
      if (i + 1 < data.length) expect(point.bucket_end, `${label}: buckets ${i} and ${i + 1} meet`).toBe(data[i + 1].bucket_start);
    }
  };
  // role=img and its name: WidgetScoreDistribution.jsx:146-148; the tile wrapper is
  // DashboardDetailView.jsx:515 (data-widget-id).
  const checkHistogram = async (scope: Locator, label: string) => {
    const histogram = scope.getByRole('img', { name: expectedHistogramName(templateName), exact: true });
    await uiExpect(histogram).toBeVisible();
    await expect.poll(() => barValues(histogram), { timeout: UI_READY, message: `${label}: drawn bar values` })
      .toEqual(EXPECTED_COUNTS);
    // Only after the histogram rendered: the note would render in the same pass
    // (WidgetScoreDistribution.jsx:141-173).
    await uiExpect(page.getByText(UNSCORED_NOTE)).toHaveCount(0);
    await uiExpect(page.getByText(NO_NUMERIC_SCORES, { exact: true })).toHaveCount(0);
    await testInfo.attach(`${label}-screenshot`, { contentType: 'image/png', body: await page.screenshot() });
  };

  try {
    await test.step('seed: five single-trace exports, one answer each', async () => {
      for (const [i, answer] of ANSWERS.entries()) {
        const seed = await sendTrace(req, {
          collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
          rootName: `${prefix}-t${i}-root`, childName: `${prefix}-t${i}-child`,
          childAttributes: { [mapping.answer]: answer, [mapping.marker]: markers[i] },
        });
        seeds.push(seed);
        await attach(`seeded-trace-${i}`, { ...seed, answer, marker: markers[i],
          organizationId: actor.organizationId, workspaceId: actor.workspaceId });
      }
      // The collector creates the project row while it handles the send. project_id leads the
      // sorting keys below: with it each FINAL read covers this project, not every project.
      let projects: ProjectRow[] = [];
      const traceStrings = bindings(seeds.map(s => s.traceId), 'String');
      await expect.poll(async () => {
        if (projects.length === 0) {
          projects = await probe.pg<ProjectRow>(
            'SELECT id, organization_id, workspace_id FROM tracer_project WHERE name=$1', [projectName]);
          if (projects.length === 0) return [];
        }
        return (await probe.ch<{ id: string }>(
          `SELECT id FROM spans FINAL WHERE project_id={p:UUID} AND trace_id IN (${traceStrings.sql}) ORDER BY id`,
          { ...traceStrings.params, p: projects[0].id })).map(r => r.id);
      }, { ...POLL.SPAN_VISIBLE, message: 'all ten seeded spans in spans FINAL' })
        .toEqual(seeds.flatMap(s => s.spanIds).sort());
      expect(projects).toHaveLength(1);
      expect(projects[0]).toMatchObject({ organization_id: actor.organizationId, workspace_id: actor.workspaceId });
      projectId = projects[0].id;
      // The distribution query joins curated traces (query_builders/dashboard.py:2102-2108), which
      // the collector writes separately (flows/observe/trace-ingestion.spec.ts:56-64).
      const traceUUIDs = bindings(seeds.map(s => s.traceId), 'UUID');
      await expect.poll(async () => (await probe.ch<{ id: string }>(
        // Not "toString(id) AS id": ClickHouse would read that alias in WHERE and match nothing.
        `SELECT id FROM traces FINAL WHERE project_id={p:UUID} AND id IN (${traceUUIDs.sql}) ORDER BY toString(id)`,
        { ...traceUUIDs.params, p: projectId }))
        .map(r => r.id).sort(), { ...POLL.SPAN_VISIBLE, message: 'five curated traces in traces FINAL' })
        .toEqual(seeds.map(s => s.traceId).sort());
      await attach('project', { projectId, projectName });
    });

    await test.step('seed: percentage template, project binding and one historical task', async () => {
      await mockModel.assertReady();
      templateId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
        name: templateName, eval_type: 'llm', instructions, model: mockModel.model,
        output_type: 'percentage', pass_threshold: 0.5, choice_scores: null,
        check_internet: false, error_localizer_enabled: false,
      })).result.id;
      await attach('template', { templateId, templateName, instructions });
      configId = (await actor.api.post<Created>(CONFIGS, {
        project: projectId, eval_template: templateId, name: configName, model: mockModel.model,
        mapping, config: { mapping }, error_localizer: false,
      })).result.id;
      await attach('config', { configId, configName, projectId, templateId, mapping, modelId: mockModel.id });
      await mockModel.assertReady();
      const now = Date.now();
      const taskBody = { name: taskName, project: projectId, evals: [configId],
        filters: { project_id: projectId, span_id: seeds.map(s => s.spanIds[1]),
          date_range: [new Date(now - 3_600_000).toISOString(), new Date(now + 3_600_000).toISOString()] },
        run_type: 'historical', row_type: 'spans', spans_limit: seeds.length, sampling_rate: 100 };
      taskId = (await actor.api.post<Created>(TASKS, taskBody)).result.id;
      await attach('task', { taskId, request: taskBody });
    });

    await test.step('storage: check 1, the ledger in Postgres then ClickHouse FINAL', async () => {
      // Task detail is unwrapped and ends 'completed' even with one errored span
      // (flows/evals/catalog-result-types.spec.ts:261-262; eval-log-source-navigation.spec.ts:127-135).
      await expect.poll(async () => (await actor.api.get<{ status: string }>(`${TASKS}${taskId}/`)).status,
        { ...POLL.EVAL_RESULT, message: 'the eval task completes' }).toBe('completed');
      // No status filter: the error row is part of the claim. Poll a state (every seeded trace has
      // a terminal row), then compare the exact facts once (shape from
      // flows/evals/eval-log-source-navigation.spec.ts:144-161).
      let rows: LedgerRow[] = [];
      try {
        await expect.poll(async () => {
          rows = await probe.pg<LedgerRow>(`SELECT log_id::text AS log_id, status, source,
            organization_id::text AS organization_id, config::text AS config
            FROM usage_apicalllog WHERE source_id=$1 AND deleted=false ORDER BY log_id`, [templateId]);
          return rows.filter(row => TERMINAL_LEDGER_STATUSES.includes(row.status))
            .map(row => String(parseConfig(row.config).trace_id)).sort();
        }, { ...POLL.ASYNC_JOB, message: 'one terminal ledger row per seeded trace' })
          .toEqual(seeds.map(s => s.traceId).sort());
      } finally {
        await attach('ledger-postgres', rows);
      }
      pgFacts = rows.map(ledgerFact);
      await attach('ledger-log-ids', pgFacts.map(({ log_id, trace_id, status }) => ({ log_id, trace_id, status })));
      const expectedFacts = seeds.map((seed, i) => ({
        status: EXPECTED_LEDGER[i].status, source: EXPECTED_LEDGER_SOURCE, organization_id: actor.organizationId,
        config_source: EXPECTED_LEDGER_SOURCE, project_id: projectId, trace_id: seed.traceId, span_id: seed.spanIds[1],
        output: EXPECTED_LEDGER[i].output,
        reason: EXPECTED_LEDGER[i].status === 'success' ? `${verdict} saw ${markers[i]}` : null,
      }));
      expect(sortedBy(pgFacts.map(({ log_id: _logId, ...fact }) => fact), fact => String(fact.trace_id)),
        'Postgres usage_apicalllog facts').toEqual(sortedBy(expectedFacts, fact => fact.trace_id));

      // EvalUsage and the dashboard read the PeerDB mirror (schema.py:1750-1809); FINAL folds the
      // processing -> terminal versions (flows/evals/eval-log-source-navigation.spec.ts:166-173).
      const expectedMirror = pgFacts.map(fact => {
        const i = seeds.findIndex(seed => seed.traceId === fact.trace_id);
        return { log_id: fact.log_id, status: EXPECTED_LEDGER[i].status, trace_id: seeds[i].traceId,
          score: EXPECTED_LEDGER[i].status === 'success' ? EXPECTED_LEDGER[i].output : null };
      });
      let mirror: ChLedgerRow[] = [];
      try {
        await expect.poll(async () => {
          mirror = await probe.ch<ChLedgerRow>(`SELECT toString(log_id) AS log_id, status, eval_trace_id,
            eval_score, eval_output_str FROM usage_apicalllog FINAL
            WHERE organization_id = {o:UUID} AND source_id = {t:String} AND deleted = 0 AND _peerdb_is_deleted = 0`,
          { o: actor.organizationId, t: templateId });
          // The error row's eval_score is not asserted; eval_output_str is attached, not asserted.
          return sortedBy(mirror.map(row => ({ log_id: row.log_id, status: row.status, trace_id: row.eval_trace_id,
            score: row.status === 'success' ? row.eval_score : null })), row => row.log_id);
        }, { ...POLL.CDC_VISIBLE, message: 'the five ledger rows in usage_apicalllog FINAL' })
          .toEqual(sortedBy(expectedMirror, row => row.log_id));
      } finally {
        await attach('ledger-clickhouse', mirror);
      }
    });

    page.on('response', onResponse);

    // Dashboard and widget locators, the 200 statuses and the post-save URL are DASH-E2E-010's
    // (flows/dashboards/trace-numeric-annotation-widget.spec.ts:566-583, :588, :645-651; its
    // receipt reader accepts only 200 at :232-249); 'Untitled widget' is
    // WidgetEditorView.jsx:4633, 'Select Metric' is WidgetEditorView.jsx:7009.
    await test.step('UI: create a dashboard and name it', async () => {
      await page.goto('/dashboard/dashboards', { waitUntil: 'domcontentloaded' });
      const [created] = await Promise.all([
        page.waitForResponse(r => apiPath(r) === DASHBOARDS && r.request().method() === 'POST', { timeout: UI_READY }),
        page.getByRole('button', { name: /^create dashboard$/i }).click(),
      ]);
      expect(created.status(), 'create dashboard HTTP status').toBe(200);
      dashboardId = ((await created.json()) as Created).result.id;
      expect(dashboardId).toMatch(/^[0-9a-f-]{36}$/);
      await attach('dashboard', { dashboardId, dashboardName });
      await page.getByRole('heading', { name: 'Untitled', exact: true }).click();
      await page.getByPlaceholder('Untitled Dashboard').fill(dashboardName);
      const [renamed] = await Promise.all([
        page.waitForResponse(r => apiPath(r) === `${DASHBOARDS}${dashboardId}/`
          && ['PATCH', 'PUT'].includes(r.request().method()), { timeout: UI_READY }),
        page.getByPlaceholder('Untitled Dashboard').press('Enter'),
      ]);
      expect(renamed.status(), 'rename dashboard HTTP status').toBe(200);
      expect(renamed.request().postDataJSON()).toMatchObject({ name: dashboardName });
    }, { timeout: UI_READY });

    await test.step('UI: add a widget, name it and choose 7D', async () => {
      await page.getByTestId('empty-dashboard-custom-chart-card').click();
      await page.getByText('Untitled widget', { exact: true }).click();
      await page.getByPlaceholder('Untitled widget').fill(widgetName);
      await page.getByPlaceholder('Untitled widget').press('Enter');
      await page.getByText(TIME_PRESET, { exact: true }).click();
    }, { timeout: UI_READY });

    await test.step('UI: pick the eval under Evals in the metric picker', async () => {
      await page.getByText('Select Metric', { exact: true }).click();
      await page.getByLabel(new RegExp(`^${EVALS_CATEGORY} property count: `)).locator('..')
        .getByText(EVALS_CATEGORY, { exact: true }).click();
      const search = page.getByPlaceholder(METRIC_SEARCH);
      await search.fill('');
      await search.fill(templateName);
      // WidgetCatalogOption is named "<display name> (score, <source label>)"
      // (WidgetEditorView.jsx:493-517), anchored on the minted name.
      const option = page.getByRole('button', {
        name: new RegExp(`^${escapeRegExp(templateName)} \\(score, ${escapeRegExp(METRIC_SOURCE_LABEL)}\\)$`) });
      await uiExpect(option).toHaveCount(1);
      await option.click();
    }, { timeout: UI_READY });

    await test.step('UI: switch to Distribution and read the preview histogram', async () => {
      const since = Date.now();
      await page.getByRole('combobox').filter({ hasText: LINE_CHART_TYPE }).click();
      await page.getByRole('option', { name: DISTRIBUTION_OPTION, exact: true }).click();
      const preview = await distributionReceipt(since, 'editor-preview');
      previewBody = preview.request!;
      await attach('captured-distribution-query-body', previewBody);
      await attach('editor-preview-metric', assertPreviewBody(previewBody));
      checkDistribution(preview.body!, 'editor preview response');
      await checkHistogram(page.locator('body'), 'editor-preview');
    }, { timeout: UI_READY });

    await test.step('UI: save the widget and read the saved tile', async () => {
      const since = Date.now();
      const [saved] = await Promise.all([
        page.waitForResponse(r => apiPath(r) === `${DASHBOARDS}${dashboardId}/widgets/`
          && r.request().method() === 'POST', { timeout: UI_READY }),
        page.getByRole('button', { name: 'Save', exact: true }).click(),
      ]);
      // Capture only. The first claim about what was saved is the stored chart_type below.
      const sent = saved.request().postDataJSON() as { name: string; query_config: QueryConfig; chart_config: ChartConfig };
      const savedBody = await saved.json() as { result: WidgetDetail };
      await attach('saved-widget', { status: saved.status(), request: sent, response: savedBody });
      expect(saved.status(), 'save widget HTTP status').toBe(200);
      widgetId = savedBody.result.id;
      savedChartConfig = sent.chart_config;
      await attach('widget', { dashboardId, widgetId, widgetName });

      // Check 3, storage half: the row exists once the save response returned. Columns as
      // flows/dashboards/trace-numeric-annotation-widget.spec.ts:403-406.
      await test.step('storage: check 3, the saved widget row', async () => {
        const widgets = await probe.pg<WidgetRow>(`SELECT id, name, dashboard_id, query_config, chart_config, deleted
          FROM tracer_dashboardwidget WHERE dashboard_id=$1 ORDER BY id`, [dashboardId]);
        await attach('widget-rows', widgets);
        expect(widgets.map(row => row.chart_config.chart_type), 'stored chart_type').toEqual([EXPECTED_CHART_TYPE]);
        expect(widgets[0].query_config.query_mode, 'stored query_mode').toBe(EXPECTED_QUERY_MODE);
        expect(widgets[0].query_config.metrics.map(m => ({ type: m.type, aggregation: m.aggregation, property_id: m.property_id })),
          'stored metric').toEqual([{ type: 'eval_metric', aggregation: EXPECTED_AGGREGATION, property_id: `eval_template:${templateId}` }]);
        expect(widgets, 'stored widget row').toEqual([{ id: widgetId, name: widgetName, dashboard_id: dashboardId,
          query_config: previewBody, chart_config: savedChartConfig, deleted: false }]);
        const dashboards = await probe.pg<DashboardRow>(
          'SELECT id, name, workspace_id, deleted FROM tracer_dashboard WHERE id=$1', [dashboardId]);
        expect(dashboards, 'stored dashboard row').toEqual([{ id: dashboardId, name: dashboardName,
          workspace_id: actor.workspaceId, deleted: false }]);
      });

      await uiExpect(page).toHaveURL(new RegExp(`/dashboard/dashboards/${dashboardId}$`));
      // With no dashboard date filter the tile posts the stored query_config unchanged
      // (WidgetChart.jsx:139-149; DashboardDetailView.jsx:766-777).
      const tileQuery = await distributionReceipt(since, 'saved-tile');
      expect(tileQuery.request, 'saved tile request').toEqual(previewBody);
      checkDistribution(tileQuery.body!, 'saved tile response');
      const tile = page.locator(`[data-widget-id="${widgetId}"]`);
      await uiExpect(tile.getByText(widgetName, { exact: true })).toBeVisible();
      await checkHistogram(tile, 'saved-tile');
    }, { timeout: UI_READY });

    await test.step('UI: reload the dashboard and read the tile again', async () => {
      const since = Date.now();
      await page.reload({ waitUntil: 'domcontentloaded' });
      const reloaded = await distributionReceipt(since, 'reloaded-tile');
      expect(reloaded.request, 'reloaded tile request').toEqual(previewBody);
      checkDistribution(reloaded.body!, 'reloaded tile response');
      const tile = page.locator(`[data-widget-id="${widgetId}"]`);
      await uiExpect(tile.getByText(widgetName, { exact: true })).toBeVisible();
      await checkHistogram(tile, 'reloaded-tile');
    }, { timeout: UI_READY });

    await test.step('API: check 2, replay the editor\'s distribution body', async () => {
      // This check's only input; its one-sided proof edits this line alone.
      const replayBody: QueryConfig = { ...previewBody! };
      await expect.poll(async () => {
        const response = await actor.api.post<QueryEnvelope>(QUERY, replayBody);
        replays.push({ request: replayBody, response });
        await attach(`query-replay-${replays.length}`, { request: replayBody, response });
        return response.result.query_complete;
      }, { ...POLL.ASYNC_JOB, message: 'the replayed distribution query completes' }).toBe(true);
      checkDistribution(replays[replays.length - 1].response, 'API replay');
    });

    await test.step('API: check 3, the widget detail GET', async () => {
      const detail = await actor.api.get<WidgetDetail>(`${DASHBOARDS}${dashboardId}/widgets/${widgetId}/`);
      await attach('widget-detail', detail);
      expect(detail.chart_config.chart_type, 'detail chart_type').toBe(EXPECTED_CHART_TYPE);
      expect({ id: detail.id, name: detail.name, query_config: detail.query_config, chart_config: detail.chart_config },
        'widget detail').toEqual({ id: widgetId, name: widgetName, query_config: previewBody, chart_config: savedChartConfig });
    });
  } finally {
    page.off('response', onResponse);
    await attach('dashboard-query-receipts', queryReceipts);
    await req.dispose();
  }
});
