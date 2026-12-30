import { createHash } from 'node:crypto';
import { request, type Browser, type BrowserContext, type Page, type Request, type Response, type TestInfo } from '@playwright/test';
import { ApiError } from '../../lib/api-client';
import { authInitScript } from '../../lib/auth';
import { expect, test } from '../../lib/mock-model-fixtures';
import type { registerMockModel } from '../../lib/managed-mock';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import type { TestActor } from '../../lib/provisioning';
import { mirroredTime, POLL, spanAttributes, type StateProbe } from '../../lib/state-probe';
import { E2E } from '../../lib/env';

// model_hub/serializers/contracts.py: EvalTemplateCreateV2/UpdateRequestSerializer;
// tracer/serializers/custom_eval_config.py and eval_task.py: public setup writes.
const TEMPLATES = '/model-hub/eval-templates/';
const CONFIGS = '/tracer/custom-eval-config/';
const TASKS = '/tracer/eval-task/';
// TraceGrid/SpanGrid, trace-detail.js, PrimaryGraph and dashboard.py native reads.
const LIST = '/tracer/trace/list_traces_of_session/';
const SPAN_LIST = '/tracer/observation-span/list_spans_observe/';
const GRAPH = '/tracer/trace/get_graph_methods/';
const METRICS = '/tracer/dashboard/metrics/';
const VALUES = '/tracer/dashboard/filter_values/';
const UI_READY = 60_000; // README: first-paint budget; step ceilings bound chaining.
// Same conditions and timeouts as POLL.EVAL_RESULT / POLL.MIRROR_VISIBLE; only the retry interval is
// shorter, so a task or mirror row that is ready is seen within 1-2 s instead of up to 5 s.
const EVAL_DONE = { ...POLL.EVAL_RESULT, intervals: [1000, 2000] };
const MIRROR_DONE = { ...POLL.MIRROR_VISIBLE, intervals: [1000, 2000] };
// Same condition and intervals as POLL.SPAN_VISIBLE; only the timeout is wider. This flow seeds
// OTLP traces while the shard's other workers ingest too, and the collector's TrajectDB insert can
// land after 15 s under that load.
const SEED_VISIBLE = { ...POLL.SPAN_VISIBLE, timeout: 90_000 };
const MOCK_USAGE = { prompt_tokens: 7, completion_tokens: 7, total_tokens: 14 };
// stack/mock-llm/server.mjs: echo of the last user message, fixed token usage.

export type CatalogResultTypesMode = 'scores' | 'choices-and-invalid';

type Created = { result: { id: string } };
type FamilyKey = 'pf' | 'score' | 'scored_choice' | 'choice' | 'multi';
type TypedValue = {
  output_bool: boolean | null; output_float: number | null;
  output_str: null | { score: number; choice?: string; choices?: string[] };
  output_str_list: string[];
};
type Family = {
  key: FamilyKey; name: string; attribute: string;
  wireType: 'pass_fail' | 'percentage' | 'deterministic';
  catalogType: 'PASS_FAIL' | 'SCORE' | 'CHOICES';
  choiceScores: Record<string, number> | null; choices: string[];
  // Inputs and expected outputs are separate literals: negative proofs must
  // perturb only an expected field, never a value also interpolated into input.
  answers: [string, string]; invalidAnswers: [string, string];
  expected: [TypedValue, TypedValue]; labels: [string[], string[]];
  templateId: string; configId: string;
};
type Fact = {
  id: string; custom_eval_config_id: string; eval_task_id: string;
  trace_id: string; observation_span_id: string; trace_session_id: null;
  target_type: string; status: string; error: boolean; error_message: string | null;
  skipped_reason: string | null; config_hash: string | null; deleted: boolean;
  output_bool: boolean | null; output_float: number | null; output_str: string | null;
  output_str_list: string[]; eval_explanation: string | null;
  output_metadata: { usage?: typeof MOCK_USAGE } | null; created_at: string;
};
type MirrorFact = Omit<Fact, 'output_str_list' | 'output_metadata'> & {
  output_str_list: string; output_metadata: string | null;
};
type Filter = { column_id: string; property_id: string; display_name: string; filter_config: {
  col_type: string; filter_type: string; filter_op: string; filter_value: unknown;
} };
type ListBody = { result: { table: { trace_id: string }[]; metadata: {
  has_more: boolean; next_cursor: string | null; query_complete: boolean;
  query_status: string; query_error_code: string | null; total_rows_is_lower_bound: boolean;
} } };
// observation_span.py:SpanObserveListResponseSerializer and its span list.
type SpanListBody = { status: boolean; result: {
  table: { project_id: string; trace_id: string; span_id: string; span_name: string }[];
  metadata: { total_rows: number } & Partial<ListBody['result']['metadata']>; config: unknown[];
} };
type NativeRead = { startedAt: number; origin: string; path: string; method: string;
  params: ReturnType<typeof listParams> | null; paramsUnreadable: boolean;
  scope: { organizationId: string | null; workspaceId: string | null; authorized: boolean };
  state: string; failedAt?: number; errorText?: string | null; receivedAt?: number;
  status?: number; requestId?: string | null; contentType?: string };
type Metric = { property_id: string; name: string; display_name: string; output_type: string };
type CatalogBody = { result: { metrics: Metric[]; has_more: boolean;
  next_cursor: string | null; query_complete: boolean; query_status: string } };
type ValuesBody = { result: { values: { value: string; label: string }[];
  has_more: boolean; next_cursor: string | null; query_complete: boolean; query_status: string } };
type EvalDetail = {
  eval_config_id: string; eval_name: string; output_type: string; score: number | null;
  score_label: string | null; score_items: string[] | null; result: unknown;
  explanation: string | null; status: string; error: boolean; skipped: boolean;
};
type SpanEntry = { observation_span: { id: string }; eval_scores: EvalDetail[]; children: SpanEntry[] };
type DetailBody = { result: { trace: { id: string }; observation_spans: SpanEntry[] } };
type GraphBody = { result: { query_complete: boolean; query_status: string;
  query_sampled: boolean; query_exact: boolean; query_provenance: string;
  data: { timestamp: string; value: number | null; primary_traffic: number | null }[] } };
type Selection = { label: string; op: string; value: number | number[] | string[]; indexes: number[] };

// Domain parsing only, not a fixture/probe extension. TraceGrid serializes its
// filters even when readQuery changes GET to POST; PrimaryGraph sends an array.
function listParams(outgoing: Request): Record<string, string | number> {
  return outgoing.method() === 'POST' ? outgoing.postDataJSON()
    : Object.fromEntries(new URL(outgoing.url()).searchParams);
}
function requestFilters(outgoing: Request): Filter[] {
  return new URL(outgoing.url()).pathname === GRAPH ? outgoing.postDataJSON().filters
    : JSON.parse(String(listParams(outgoing).filters));
}
// StateProbe.tdb accepts scalar bindings only. Expand the small fixture ID set
// into separately bound values; never interpolate the UUID/span values as SQL.
function idBindings(ids: string[], type: 'String' | 'UUID') {
  expect(ids.length).toBeGreaterThan(0);
  return { sql: ids.map((_, i) => `{id${i}:${type}}`).join(', '),
    params: Object.fromEntries(ids.map((id, i) => [`id${i}`, id])) };
}
function selectedEntry(entries: SpanEntry[], id: string): SpanEntry | undefined {
  for (const entry of entries) {
    if (entry.observation_span.id === id) return entry;
    const nested = selectedEntry(entry.children, id);
    if (nested) return nested;
  }
}
// BaseQueryBuilder.time_bucket_expr: actual graph buckets use logger.created_at,
// NOT the input span's time. UTC preserves a run that crosses a bucket boundary.
function bucketAt(created: string, interval: string): string {
  const d = new Date(created);
  d.setUTCSeconds(0, 0);
  if (interval !== 'minute') d.setUTCMinutes(0);
  if (['day', 'week', 'month', 'year'].includes(interval)) d.setUTCHours(0);
  if (interval === 'week') d.setUTCDate(d.getUTCDate() - (d.getUTCDay() + 6) % 7);
  if (interval === 'month' || interval === 'year') d.setUTCDate(1);
  if (interval === 'year') d.setUTCMonth(0);
  expect(['minute', 'hour', 'day', 'week', 'month', 'year']).toContain(interval);
  return d.toISOString();
}

// BaseQueryBuilder.format_time_series/_normalize_timestamp emit UTC bucket
// strings without tzinfo. Do not let the runner's local timezone shift them.
function graphTimestampUTC(timestamp: string): string {
  const zoned = /(?:Z|[+-]\d{2}:\d{2})$/.test(timestamp);
  return new Date(zoned ? timestamp : `${timestamp}Z`).toISOString();
}

export async function runCatalogResultTypes(
  mode: CatalogResultTypesMode,
  { browser, page, actor, probe, mockModel }: {
    browser: Browser;
    page: Page;
    actor: TestActor;
    probe: StateProbe;
    mockModel: Awaited<ReturnType<typeof registerMockModel>>;
  },
  testInfo: TestInfo,
) {
  test.setTimeout(4_080_000);
  // Approved ceiling: source 180 + valid task 90 + mirror 60 + UI edit 2*60 +
  // 5*(discovery + 2 detail inspections + 4 filters)*60 + graph selection 120 +
  // invalid tasks 180 + invalid mirror 60 + invalid UI (60 malformed detail +
  // 60 malformed filter + 60 API replays + 2 seeds * 5 families * 60 detail
  // inspections = 780) + invalid source 90 + setup headroom 60.
  page.setDefaultTimeout(UI_READY);
  const req = await request.newContext();
  let extraContext: BrowserContext | undefined;
  const suffix = `${testInfo.workerIndex}-${mode === 'scores' ? 's' : 'c'}-${Date.now().toString(36)}`;
  const prefix = `e2e-eval3-${suffix}`;
  const verdict = `e2e-typed-verdict-${suffix}`;
  const alpha = `Alpha-${suffix}`, beta = `Beta-${suffix}`, gamma = `Gamma-${suffix}`;
  const low = `Low-${suffix}`, high = `High-${suffix}`, missing = `Unknown-${suffix}`;
  const empty: TypedValue = { output_bool: null, output_float: null, output_str: null, output_str_list: [] };
  const allFamilies: Family[] = [
    { key: 'pf', wireType: 'pass_fail', catalogType: 'PASS_FAIL', choiceScores: null,
      choices: ['Passed', 'Failed'], answers: ['"Pass"', '"Fail"'],
      invalidAnswers: ['"Maybe"', '"Maybe"'],
      expected: [{ ...empty, output_bool: true }, { ...empty, output_bool: false }], labels: [['Pass'], ['Fail']] },
    { key: 'score', wireType: 'percentage', catalogType: 'SCORE', choiceScores: null,
      choices: [], answers: ['0.2', '0.8'], invalidAnswers: ['"not-a-number"', '"not-a-number"'],
      expected: [{ ...empty, output_float: 0.2 }, { ...empty, output_float: 0.8 }], labels: [['20%'], ['80%']] },
    { key: 'scored_choice', wireType: 'percentage', catalogType: 'SCORE', choiceScores: { [low]: 0.2, [high]: 0.8 },
      choices: [], answers: [JSON.stringify(low), JSON.stringify(high)],
      invalidAnswers: [JSON.stringify(missing), JSON.stringify(missing)],
      expected: [{ ...empty, output_float: 0.2, output_str: { score: 0.2, choice: low } },
        { ...empty, output_float: 0.8, output_str: { score: 0.8, choice: high } }], labels: [['20%'], ['80%']] },
    { key: 'choice', wireType: 'deterministic', catalogType: 'CHOICES',
      choiceScores: { [alpha]: 1, [beta]: 0.5, [gamma]: 0 }, choices: [alpha, beta, gamma],
      answers: [JSON.stringify(alpha), JSON.stringify(gamma)],
      invalidAnswers: [JSON.stringify(missing), JSON.stringify(missing)],
      expected: [{ ...empty, output_str: { score: 1, choice: alpha }, output_str_list: [alpha] },
        { ...empty, output_str: { score: 0, choice: gamma }, output_str_list: [gamma] }], labels: [[alpha], [gamma]] },
    { key: 'multi', wireType: 'deterministic', catalogType: 'CHOICES',
      choiceScores: { [alpha]: 1, [beta]: 0.5, [gamma]: 0 }, choices: [alpha, beta, gamma],
      answers: [JSON.stringify([alpha, beta]), JSON.stringify([gamma])],
      // Preserve BOTH unknown-member and empty-list semantic gates. Other
      // families repeat their invalid witness on these two real child inputs.
      invalidAnswers: [JSON.stringify([alpha, missing]), '[]'],
      expected: [{ ...empty, output_str: { score: 0.75, choices: [alpha, beta] }, output_str_list: [alpha, beta] },
        { ...empty, output_str: { score: 0, choices: [gamma] }, output_str_list: [gamma] }], labels: [[alpha, beta], [gamma]] },
  ].map(f => ({ ...f, name: `${prefix}-${f.key}-judge`, attribute: `eval3_answer_${f.key}`,
    templateId: '', configId: '' } as Family));
  // Split EVAL-E2E-003 across two shards: `scores` covers SCORE families (with
  // 2-lane graph + filter sweeps), while `choices-and-invalid` binds all five
  // families so eligiblePairs, PASS_FAIL/CHOICES sweeps, and full 5-family
  // invalid/exclusion proofs remain intact.
  const families = mode === 'scores' ? allFamilies.filter(f => f.catalogType === 'SCORE') : allFamilies;
  const inspectedFamilies = mode === 'scores' ? families : families.filter(f => f.catalogType !== 'SCORE');
  let projectId = '';
  const allTaskIds: string[] = [];
  const seeds: SeededTrace[] = [];
  const markers = [`marker-A-${suffix}`, `marker-B-${suffix}`];
  const rootNames = [`${prefix}-A-root`, `${prefix}-B-root`];
  const childNames = [`${prefix}-A-child`, `${prefix}-B-child`];
  let validFacts: Fact[] = [];
  const attach = (name: string, value: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(value),
  });
  // models/observation_span.py + 006_cdc_dicts_and_views.sql: PG bool -> Bool,
  // every column Nullable. JSON fields and times travel as text. Never infer NULL
  // from false/zero/empty values.
  // nullable bool/float/string MUST remain null, not zero/empty substitutions.
  const columns = `id, custom_eval_config_id, eval_task_id, trace_id, observation_span_id,
    trace_session_id, target_type, status, error, error_message, skipped_reason,
    config_hash, deleted, output_bool, output_float, output_str, output_str_list,
    eval_explanation, output_metadata`;
  const readPG = (taskIds: string[]) => probe.pg<Fact>(`SELECT ${columns},
    to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') AS created_at
    FROM tracer_eval_logger WHERE eval_task_id = ANY($1) ORDER BY id::text`, [taskIds]);
  const readMirror = async (taskIds: string[]) => {
    const bind = idBindings(taskIds, 'String');
    return (await probe.tdb<MirrorFact>(`SELECT ${columns}, created_at
    FROM pg_tracer_eval_logger FINAL WHERE eval_task_id IN (${bind.sql}) ORDER BY id`,
    bind.params)).map(row => {
    expect(typeof row.error).toBe('boolean');
    expect(typeof row.deleted).toBe('boolean');
    expect([null, false, true]).toContain(row.output_bool);
    return { ...row,
      output_str_list: JSON.parse(row.output_str_list),
      output_metadata: row.output_metadata === null ? null : JSON.parse(row.output_metadata),
      created_at: new Date(mirroredTime(row.created_at)).toISOString() } as Fact;
    });
  };
  const complete = (body: ListBody, soft = false) => (soft ? expect.soft : expect)(body.result.metadata).toMatchObject({
    has_more: false, next_cursor: null, query_complete: true, query_status: 'complete',
    query_error_code: null, total_rows_is_lower_bound: false,
  });
  const traceURL = () => `/dashboard/observe/${projectId}/llm-tracing?selectedTab=trace`;
  const spanURL = () => `/dashboard/observe/${projectId}/llm-tracing?selectedTab=spans`;
  const traceCellsOf = (targetPage: Page) => targetPage.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');
  const instructions = `Reply with exactly this JSON: {"result": {{answer}}, "explanation": "${verdict} saw {{marker}}"}`;
  const createConfig = async (templateId: string, name: string, mapping: Record<string, string>) =>
    (await actor.api.post<Created>(CONFIGS, { project: projectId, eval_template: templateId,
      name, model: mockModel.model, mapping, config: { mapping }, error_localizer: false })).result.id;

  const createTask = async (label: string, configs: string[], targets: SeededTrace[]) => {
    // PRE-DISPATCH VETO includes the opted-in background routes/source/pollers.
    await mockModel.assertReady();
    const now = Date.now();
    const body = { name: `${prefix}-${label}`, project: projectId, evals: configs,
      filters: { project_id: projectId,
        date_range: [new Date(now - 3_600_000).toISOString(), new Date(now + 3_600_000).toISOString()],
        span_id: targets.map(t => t.spanIds[1]) },
      run_type: 'historical', row_type: 'spans', spans_limit: targets.length, sampling_rate: 100 };
    const { result: { id } } = await actor.api.post<Created>(TASKS, body);
    allTaskIds.push(id);
    await attach(`task-${label}`, { id, request: body });
    await expect.poll(async () => (await actor.api.get<{ status: string }>(`${TASKS}${id}/`)).status,
      EVAL_DONE).toBe('completed');
    return id;
  };

  // Read-only evidence of the IMPLICIT background branch, never trigger it here.
  // Eligibility / deterministic workflow name is NOT a dispatch/completion receipt.
  const clusteringEvidence = async (phase: string) => {
    if (!projectId || !allTaskIds.length) return;
    const facts = await readPG(allTaskIds);
    const eligible = facts.filter(r => r.status === 'completed' && r.eval_explanation &&
      (r.output_bool === false || (r.output_float !== null && r.output_float < 1)));
    const memberships = await probe.pg(`SELECT m.id, m.eval_logger_id, m.trace_id, m.span_id,
      m.cluster_id, g.project_id, g.cluster_id AS cluster_key
      FROM tracer_error_cluster_traces m JOIN tracer_trace_error_group g ON g.id=m.cluster_id
      WHERE g.project_id=$1 AND m.eval_logger_id = ANY($2::uuid[]) ORDER BY m.id::text`,
      [projectId, eligible.map(r => r.id)]);
    // drop_in/runner.py prefixes the dispatch task_id with "task-".
    await attach(`clustering-${phase}`, { projectId, expectedWorkflowId: `task-eval-cluster-${projectId}`,
      eligibleLoggerIds: eligible.map(r => r.id), memberships,
      qualification: 'Observation only. No Temporal probe: dispatch, drain completion and provider routing require main evidence.',
      safetyReview: 'Opted-in background routing is freshly attested; main must still capture actual secondary workflow/run/drain outcome.' });
  };

  try {
    await attach('authoring-and-execution-boundary', { authoringApproved: true, mode, runtimeSafetyGate: 'evalBackground opt-in: awaited before provisioning and every dispatch',
      specProof: 'No managed/negative/restored proof was performed during authoring',
      plannedFamilies: families.map(({ templateId, configId, ...f }) => f) });
    // Send both OTLP traces before template POSTs and UI navigation: the first trace
    // auto-creates the project, and bursting create-v2 calls + page.goto alongside
    // sendTrace stalls POST /v1/traces past otlp-delivery.ts's 30s DELIVERY_MS budget.
    for (const i of [0, 1]) {
      seeds.push(await sendTrace(req, { collectorUrl: E2E.collectorUrl,
        apiKey: actor.apiKey, secretKey: actor.secretKey, projectName: prefix,
        rootName: rootNames[i], childName: childNames[i],
        childAttributes: { ...Object.fromEntries(families.map(f => [f.attribute, f.answers[i]])), eval3_marker: markers[i] } }));
      await attach(`source-${i}`, { seed: seeds[i], rootName: rootNames[i], childName: childNames[i],
        marker: markers[i], organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    }
    // TrajectDB/Postgres settlement polls hit storage directly, so overlap them with bounded
    // template creation (and the multi-choice UI edit) and bind configs once projectId is verified.
    const waitForSeedsSettled = async () => {
      const sourceStrings = idBindings(seeds.map(s => s.traceId), 'String');
      const sourceUUIDs = idBindings(seeds.map(s => s.traceId), 'UUID');
      await Promise.all([
        expect.poll(async () => (await probe.tdb<{ id: string }>(
          `SELECT id FROM spans FINAL WHERE trace_id IN (${sourceStrings.sql}) ORDER BY id`,
          sourceStrings.params)).map(r => r.id), SEED_VISIBLE)
          .toEqual(seeds.flatMap(s => s.spanIds).sort()),
        expect.poll(async () => (await probe.tdb<{ id: string }>(
          `SELECT trace_id AS id FROM curated_traces FINAL WHERE trace_id IN (${sourceUUIDs.sql}) ORDER BY trace_id`,
          sourceUUIDs.params)).map(r => r.id), SEED_VISIBLE)
          .toEqual(seeds.map(s => s.traceId).sort()),
      ]);
      const projects = await probe.pg<{ id: string; organization_id: string; workspace_id: string }>(
        'SELECT id, organization_id, workspace_id FROM tracer_project WHERE name=$1', [prefix]);
      expect(projects).toHaveLength(1);
      expect(projects[0]).toMatchObject({ organization_id: actor.organizationId, workspace_id: actor.workspaceId });
      projectId = projects[0].id;
      // converter.go: the collector stores these OTLP string inputs among the span's attributes.
      await Promise.all(seeds.map(async (seed, i) => {
        const sources = await probe.tdb<{ id: string; project_id: string; trace_id: string; attributes: Record<string, unknown> }>(
          'SELECT id, project_id, trace_id, attributes FROM spans FINAL WHERE project_id={p:UUID} AND trace_id={id:String} ORDER BY id',
          { p: projectId, id: seed.traceId });
        expect(sources.map(r => r.id).sort()).toEqual([...seed.spanIds].sort());
        for (const row of sources) expect(row).toMatchObject({ project_id: projectId, trace_id: seed.traceId });
        const attrs = spanAttributes(sources.find(r => r.id === seed.spanIds[1])!.attributes).attrs_string;
        expect(attrs).toMatchObject({ ...Object.fromEntries(families.map(f => [f.attribute, f.answers[i]])), eval3_marker: markers[i] });
        const root = spanAttributes(sources.find(r => r.id === seed.spanIds[0])!.attributes).attrs_string;
        for (const family of families) expect(root).not.toHaveProperty(family.attribute);
      }));
    };
    const createTemplate = async (f: Family) => {
      await mockModel.assertReady();
      f.templateId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
        name: f.name, eval_type: 'llm', instructions, model: mockModel.model,
        output_type: f.wireType, pass_threshold: 0.5, choice_scores: f.choiceScores,
        check_internet: false, error_localizer_enabled: false,
        // No multi_choice: create-v2 rejects that field. Only the real UI edit below sets it.
      })).result.id;
      await attach(`template-${f.key}`, { templateId: f.templateId, name: f.name });
      if (f.key === 'multi') {
        // README step budgets: the page load + checkbox and the Save Version round trip are
        // separate UI_READY steps; the stack probe between them is not a browser action.
        await test.step('UI: enable multiple choices on the evaluation definition', async () => {
          await page.goto(`/dashboard/evaluations/${f.templateId}`, { waitUntil: 'domcontentloaded' });
          await page.getByRole('checkbox', { name: 'Allow multiple choices (LLM can select more than one)', exact: true }).check();
        }, { timeout: UI_READY });
        await mockModel.assertReady();
        await test.step('UI: save multiple choices with the existing Save Version action', async () => {
          const update = page.waitForResponse(r => new URL(r.url()).pathname === `${TEMPLATES}${f.templateId}/update/`
            && r.request().method() === 'PUT', { timeout: UI_READY });
          const version = page.waitForResponse(r => new URL(r.url()).pathname === `${TEMPLATES}${f.templateId}/versions/create/`
            && r.request().method() === 'POST', { timeout: UI_READY });
          await page.getByRole('button', { name: 'Save Version', exact: true }).click();
          const [updated, saved] = await Promise.all([update, version]);
          expect(updated.status()).toBe(200); expect(saved.status()).toBe(200);
          const wire = updated.request().postDataJSON();
          expect(wire).toMatchObject({ instructions, model: mockModel.model, output_type: 'deterministic',
            choice_scores: f.choiceScores, pass_threshold: 0.5, multi_choice: true,
            check_internet: false, error_localizer_enabled: false });
          const body = await saved.json() as Created;
          const versions = await probe.pg<{ id: string; eval_template_id: string; config_snapshot: Record<string, unknown> }>(
            'SELECT id, eval_template_id, config_snapshot FROM model_hub_eval_template_version WHERE id=$1', [body.result.id]);
          expect(versions).toHaveLength(1);
          expect(versions[0]).toMatchObject({ eval_template_id: f.templateId,
            config_snapshot: { multi_choice: true, choice_scores: f.choiceScores, model: mockModel.model } });
          await attach('multi-native-version', { update: wire, versionRequest: saved.request().postDataJSON(), body, versions });
        }, { timeout: UI_READY });
      }
    };
    // Wait for every parallel sibling before throwing so finally { req.dispose() }
    // never races a still-running API call on fast failure.
    const settleTuple = async <T extends readonly Promise<unknown>[]>(promises: [...T]): Promise<{ [K in keyof T]: Awaited<T[K]> }> => {
      const settled = await Promise.allSettled(promises);
      const rejected = settled.find((r): r is PromiseRejectedResult => r.status === 'rejected');
      if (rejected) throw rejected.reason;
      return settled.map(r => (r as PromiseFulfilledResult<unknown>).value) as { [K in keyof T]: Awaited<T[K]> };
    };
    const runPool = async <T>(items: readonly T[], limit: number, worker: (item: T) => Promise<void>) => {
      let next = 0;
      let failed = false;
      const settled = await Promise.allSettled(Array.from({ length: Math.min(limit, items.length) }, async () => {
        while (!failed) {
          const index = next++;
          if (index >= items.length) return;
          try { await worker(items[index]); } catch (err) { failed = true; throw err; }
        }
      }));
      const rejected = settled.find((r): r is PromiseRejectedResult => r.status === 'rejected');
      if (rejected) throw rejected.reason;
    };
    // mockModel.assertReady() inspects the stack with execFileSync, which blocks this worker's
    // event loop for ~10 s per call. Overlapping three of slot 1's API-template probes with the
    // multi-choice UI edit left the checkbox action waiting 46.8 s of its 60 s step on CI.
    // So create the multi-choice template and run its UI edit first, while only the async
    // seed polls run alongside. Then bind it and create the API-only templates, still capped
    // at 2 concurrent writes.
    const multiFirst = families.filter(f => f.key === 'multi');
    const templateOrder = [...multiFirst, ...families.filter(f => f.key !== 'multi')];
    const seedsReady = waitForSeedsSettled();
    await settleTuple([
      seedsReady,
      (async () => {
        for (const f of multiFirst) await createTemplate(f);
        await runPool(templateOrder, 2, async f => {
          if (!multiFirst.includes(f)) await createTemplate(f);
          await seedsReady;
          f.configId = await createConfig(f.templateId, f.name, { answer: f.attribute, marker: 'eval3_marker' });
          await attach(`binding-${f.key}`, { templateId: f.templateId, configId: f.configId, projectId,
            modelId: mockModel.id, model: mockModel.model });
        });
      })(),
    ]);

    await test.step('backend check 1: exact definition, task and source/config scope', async () => {
      await runPool(families, 4, async f => {
        const [defs, configs] = await Promise.all([
          probe.pg<{ id: string; organization_id: string; workspace_id: string; model: string;
            multi_choice: boolean; choice_scores: Record<string, number> | null; config: Record<string, unknown> }>(
            'SELECT id, organization_id, workspace_id, model, multi_choice, choice_scores, config FROM model_hub_evaltemplate WHERE id=$1', [f.templateId]),
          probe.pg<{ id: string; project_id: string; eval_template_id: string; model: string;
            mapping: Record<string, string>; config: { mapping: Record<string, string> }; error_localizer: boolean }>(
            'SELECT id, project_id, eval_template_id, model, mapping, config, error_localizer FROM tracer_custom_eval_config WHERE id=$1', [f.configId]),
        ]);
        expect(defs).toHaveLength(1);
        expect(defs[0]).toMatchObject({ organization_id: actor.organizationId, workspace_id: actor.workspaceId,
          model: mockModel.model, multi_choice: f.key === 'multi', choice_scores: f.choiceScores,
          config: { eval_type_id: 'CustomPromptEvaluator', rule_prompt: instructions, check_internet: false,
            error_localizer_enabled: false } });
        expect(configs).toHaveLength(1);
        expect(configs[0]).toMatchObject({ id: f.configId, project_id: projectId, eval_template_id: f.templateId,
          model: mockModel.model, mapping: { answer: f.attribute, marker: 'eval3_marker' },
          config: { mapping: { answer: f.attribute, marker: 'eval3_marker' } }, error_localizer: false });
      });
      const id = await createTask('valid', families.map(f => f.configId), seeds);
      const task = await probe.pg<{ id: string; project_id: string; status: string; row_type: string }>(
        'SELECT id, project_id, status, row_type FROM tracer_eval_task WHERE id=$1', [id]);
      expect(task).toEqual([{ id, project_id: projectId, status: 'completed', row_type: 'spans' }]);
      validFacts = await readPG([id]);
      await attach('valid-postgres', validFacts);
      expect(validFacts.map(r => `${r.custom_eval_config_id}:${r.observation_span_id}`).sort())
        .toEqual(families.flatMap(f => seeds.map(s => `${f.configId}:${s.spanIds[1]}`)).sort());
      for (const row of validFacts) {
        const source = seeds.find(s => s.spanIds[1] === row.observation_span_id)!;
        expect(row).toMatchObject({ eval_task_id: id, trace_id: source.traceId,
          trace_session_id: null, target_type: 'span', status: 'completed', error: false,
          skipped_reason: null, deleted: false });
        expect(row.config_hash).toMatch(/^[a-f0-9]{64}$/);
      }
    });

    await test.step('backend check 2: typed values, mapped explanations, mock usage and exact mirrored identities', async () => {
      for (const f of families) for (const i of [0, 1]) {
        const row = validFacts.find(r => r.custom_eval_config_id === f.configId && r.observation_span_id === seeds[i].spanIds[1])!;
        expect({ output_bool: row.output_bool, output_float: row.output_float,
          output_str: row.output_str === null ? null : JSON.parse(row.output_str), output_str_list: row.output_str_list })
          .toEqual(f.expected[i]);
        expect(row.eval_explanation).toBe(`${verdict} saw ${markers[i]}`);
        expect(row.output_metadata?.usage).toEqual(MOCK_USAGE);
      }
      await expect.poll(() => readMirror([allTaskIds[0]]), MIRROR_DONE).toEqual(validFacts);
      await attach('valid-mirror', await readMirror([allTaskIds[0]]));
      // run_entry.py deliberately dispatches for BOTH .2 and .8 and the false
      // verdict. Assert the candidates survive; do not edit them to 1.
      const eligiblePairs = validFacts.filter(r => r.output_bool === false || (r.output_float !== null && r.output_float < 1))
        .map(r => `${r.custom_eval_config_id}:${r.observation_span_id}`).sort();
      const pfFamily = families.find(f => f.key === 'pf');
      expect(eligiblePairs).toEqual([
        ...(pfFamily ? [`${pfFamily.configId}:${seeds[1].spanIds[1]}`] : []),
        ...families.filter(f => f.catalogType === 'SCORE').flatMap(f => seeds.map(s => `${f.configId}:${s.spanIds[1]}`)),
      ].sort());
      await clusteringEvidence('after-valid');
    });

    // Second isolated browser context for 2-lane UI checks (within the 4-browser
    // backend ceiling across 2 CI workers), keeping Observe localStorage separate.
    // A new context does not inherit test.use({ viewport }); match the page's.
    extraContext = await browser.newContext({
      baseURL: E2E.appUrl,
      viewport: page.viewportSize() ?? undefined,
    });
    await extraContext.addInitScript(authInitScript, {
      access: actor.tokens.access,
      refresh: actor.tokens.refresh,
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    const extraPage = await extraContext.newPage();
    extraPage.setDefaultTimeout(UI_READY);

    const openDetails = new WeakMap<Page, { spanId: string; body: DetailBody }>();
    let detailNavigation = 0;
    const inspectDetail = async (targetPage: Page, f: Family, seed: SeededTrace, childName: string, expected: TypedValue | null,
      explanation: string | null, soft = false, reuseOpenDetail = false, reuseSpanTable = false) => {
      const check = soft ? expect.soft : expect;
      if (!reuseOpenDetail) {
        openDetails.delete(targetPage);
        const label = `native-span-${f.configId}-${seed.spanIds[1]}-${++detailNavigation}`;
        const target = { family: f.key, configId: f.configId, projectId, traceId: seed.traceId, spanId: seed.spanIds[1] };
        const detailPath = `/tracer/trace/${seed.traceId}/`;
        const reads = new Map<Request, NativeRead>();
        let active = true, stage = reuseSpanTable ? detailPath : SPAN_LIST, actionAt = Date.now();
        // E4 receipt pattern, scoped to this navigation; never retain credentials.
        const onRequest = (outgoing: Request) => {
          const url = new URL(outgoing.url()), method = outgoing.method();
          if (url.origin !== new URL(E2E.apiUrl).origin ||
            !(url.pathname === SPAN_LIST && ['GET', 'POST'].includes(method) || url.pathname === detailPath && method === 'GET')) return;
          let params: NativeRead['params'] = null, paramsUnreadable = false;
          if (url.pathname === SPAN_LIST) {
            try {
              params = Object.fromEntries(Object.entries(listParams(outgoing)).filter(([key]) =>
                ['project_id', 'page_number', 'page_size', 'filters', 'cursor', 'cursor_mode', 'allow_sampled'].includes(key)));
            } catch { paramsUnreadable = true; }
          }
          const headers = outgoing.headers();
          reads.set(outgoing, { startedAt: Date.now(), origin: url.origin, path: url.pathname, method,
            params, paramsUnreadable, state: 'request_started_no_response', scope: {
              organizationId: headers['x-organization-id'] ?? null, workspaceId: headers['x-workspace-id'] ?? null,
              authorized: /^Bearer \S+$/.test(headers.authorization ?? ''),
            } });
        };
        const onFailed = (outgoing: Request) => {
          const read = reads.get(outgoing);
          if (read) Object.assign(read, { state: 'request_failed', failedAt: Date.now(), errorText: outgoing.failure()?.errorText ?? null });
        };
        const matches = (response: Response, path: string, since: number) => {
          const read = reads.get(response.request());
          return active && read !== undefined && read.startedAt >= since && read.path === path &&
            (path !== SPAN_LIST || (read.params?.project_id === projectId &&
              Number(read.params.page_number ?? 0) === 0 && !read.params.cursor));
        };
        const capture = async (response: Response, part: string) => {
          const read = reads.get(response.request())!;
          if (!active) throw new Error('Span navigation already ended');
          Object.assign(read, { state: 'response_received_body_pending', receivedAt: Date.now(), status: response.status(),
            requestId: response.headers()['x-request-id'] ?? null, contentType: response.headers()['content-type'] ?? '' });
          await attach(`${label}-${part}-head`, { target, actionAt, ...read });
          let body: unknown;
          try {
            if (!/\bapplication\/(?:[\w.-]+\+)?json\b/i.test(read.contentType!)) {
              read.state = 'non_json_body_omitted';
              throw new Error(`${part}: HTTP ${read.status}, non-JSON body omitted; requestId=${read.requestId}`);
            }
            body = await response.json();
          } catch (error) {
            if (read.state !== 'non_json_body_omitted') read.state = 'json_body_unreadable';
            await attach(`${label}-${part}-body-unavailable`, { target, actionAt, ...read });
            throw error;
          }
          if (!active) throw new Error('Span navigation ended during body read');
          read.state = 'json_body_received';
          await attach(`${label}-${part}-body`, { target, actionAt, ...read, body });
          // Infrastructure errors are hard failures even for invalid judge results.
          expect(read.status, `${part} HTTP status; requestId=${read.requestId}`).toBe(200);
          expect(read.scope).toEqual({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, authorized: true });
          return body;
        };
        targetPage.on('request', onRequest);
        targetPage.on('requestfailed', onFailed);
        try {
          if (reuseSpanTable) {
            // Dismiss the prior span's detail drawer (scoped away from the app's
            // permanent navigation drawer) and select the next row on the
            // already-proven Spans table without a redundant full SPA reload.
            const openDrawer = targetPage.locator('.MuiDrawer-paper:visible').filter({
              has: targetPage.getByRole('tab', { name: 'Evals', exact: true }),
            });
            await openDrawer.getByRole('tab', { name: 'Evals', exact: true }).focus();
            await targetPage.keyboard.press('Escape');
            await expect(openDrawer).toHaveCount(0, { timeout: UI_READY });
          } else {
            // Both branches have rejection consumers; a 503 is captured before a row wait.
            const [list] = await Promise.all([
              targetPage.waitForResponse(r => matches(r, SPAN_LIST, actionAt), { timeout: UI_READY })
                .then(r => capture(r, 'list')),
              targetPage.goto(spanURL(), { waitUntil: 'domcontentloaded' }),
            ]);
            const body = list as SpanListBody;
            expect(body.status).toBe(true);
            expect(Array.isArray(body.result.table)).toBe(true);
            expect(Array.isArray(body.result.config)).toBe(true);
            expect(typeof body.result.metadata.total_rows).toBe('number');
            for (const row of body.result.table) {
              expect(row.project_id).toBe(projectId);
              for (const value of [row.trace_id, row.span_id, row.span_name]) expect(typeof value).toBe('string');
            }
          }
          stage = detailPath; actionAt = Date.now();
          const [detail] = await Promise.all([
            targetPage.waitForResponse(r => matches(r, detailPath, actionAt), { timeout: UI_READY })
              .then(r => capture(r, 'detail')),
            targetPage.locator('.clean-data-table:visible .ag-row [col-id="span_name"]').getByText(childName, { exact: true }).click(),
          ]);
          const detailBody = detail as DetailBody;
          expect(detailBody.result.trace.id).toBe(seed.traceId);
          expect(Array.isArray(detailBody.result.observation_spans)).toBe(true);
          openDetails.set(targetPage, { spanId: seed.spanIds[1], body: detailBody });
        } catch (error) {
          try { await attach(`${label}-failure`, { target, stage, actionAt,
            state: [...reads.values()].some(r => r.path === stage && r.startedAt >= actionAt)
              ? 'see_request_states' : 'no_matching_request', requests: [...reads.values()] }); }
          finally { throw error; }
        } finally {
          active = false;
          targetPage.off('request', onRequest);
          targetPage.off('requestfailed', onFailed);
        }
      }
      const currentDetail = openDetails.get(targetPage);
      expect(currentDetail?.spanId).toBe(seed.spanIds[1]);
      const body = currentDetail!.body;
      const entry = selectedEntry(body.result.observation_spans, seed.spanIds[1]);
      check(entry, 'selected physical child must exist in the native detail tree').toBeDefined();
      const actual = entry?.eval_scores.find(e => e.eval_config_id === f.configId);
      await attach(`detail-${f.configId}-${seed.spanIds[1]}`, { body, targetSpanId: seed.spanIds[1], configId: f.configId });
      check(actual).toMatchObject({ eval_config_id: f.configId, eval_name: f.name,
        status: expected ? 'completed' : 'errored', error: !expected, skipped: false });
      if (expected) {
        check(actual?.explanation).toBe(explanation);
        check(actual?.score).toBe(expected.output_str_list.length ? null
          : expected.output_bool !== null ? (expected.output_bool ? 100 : 0) : expected.output_float! * 100);
        check(actual?.score_items).toEqual(expected.output_str_list.length ? expected.output_str_list : null);
        if (expected.output_str_list.length) check(actual?.result).toEqual(expected.output_str_list);
        else if (expected.output_bool !== null) check(actual?.result).toBe(expected.output_bool);
        else if (expected.output_str) check(JSON.parse(actual?.result as string)).toEqual(expected.output_str);
        else check(actual?.result).toBeNull();
      } else {
        check(actual).toMatchObject({ score: null, score_items: null, score_label: null, result: null });
      }
      await targetPage.getByRole('tab', { name: 'Evals', exact: true }).click();
      await targetPage.getByPlaceholder('Search evals...', { exact: true }).fill(f.name);
      const name = targetPage.getByText(f.name, { exact: true });
      await check(name).toBeVisible({ timeout: UI_READY });
      // EvalsTabView row > name cell (also holds the "Removed" chip) > name Typography.
      const row = name.locator('xpath=../..');
      const labels = expected ? (expected.output_str_list.length ? expected.output_str_list
        : [expected.output_bool !== null ? (expected.output_bool ? 'Pass' : 'Fail') : `${expected.output_float! * 100}%`]) : ['Error'];
      for (const label of labels) {
        // The row is already rendered. A missing Error badge must record a
        // failure immediately so other invalid families still get inspected.
        if (soft) check(await row.getByText(label, { exact: true }).allTextContents()).toEqual([label]);
        else await check(row.getByText(label, { exact: true })).toBeVisible({ timeout: UI_READY });
      }
      // On a reused detail drawer, prove the prior family's expanded explanation
      // unmounted under the new Evals search before expanding this family's row.
      if (expected && reuseOpenDetail) await check(targetPage.getByText(explanation!, { exact: true })).toBeHidden({ timeout: UI_READY });
      await name.click();
      if (expected) await check(targetPage.getByText(explanation!, { exact: true })).toBeVisible({ timeout: UI_READY });
      await testInfo.attach(`detail-ui-${f.configId}-${seed.spanIds[1]}`, { body: await targetPage.screenshot(), contentType: 'image/png' });
    };

    const verifyGraph = async (targetPage: Page, response: Response, f: Family, selection: Selection) => {
      expect(response.status()).toBe(200);
      const wire = response.request().postDataJSON();
      expect(wire).toMatchObject({ project_id: projectId, property: 'average', req_data_config: {
        id: f.configId, type: 'EVAL', output_type: 'SCORE', property_id: `eval_config:${f.configId}`, source: 'traces' } });
      const body = await response.json() as GraphBody;
      await attach(`graph-${f.key}-${selection.label}`, { wire, body });
      expect(body.result).toMatchObject({ query_complete: true, query_status: 'complete', query_sampled: false,
        query_exact: true, query_provenance: 'exact_snapshot' });
      const buckets = new Map<string, { scores: number[] }>();
      for (const i of selection.indexes) {
        const fact = validFacts.find(r => r.custom_eval_config_id === f.configId && r.trace_id === seeds[i].traceId)!;
        const timestamp = bucketAt(fact.created_at, wire.interval);
        const bucket = buckets.get(timestamp) ?? { scores: [] };
        bucket.scores.push(f.expected[i].output_float! * 100);
        buckets.set(timestamp, bucket);
      }
      const oracle = [...buckets].map(([timestamp, { scores }]) => ({ timestamp,
        value: scores.reduce((a, b) => a + b, 0) / scores.length, primary_traffic: scores.length }))
        .sort((a, b) => a.timestamp.localeCompare(b.timestamp));
      const positive = body.result.data.filter(p => (p.primary_traffic ?? 0) > 0)
        .map(p => ({ ...p, timestamp: graphTimestampUTC(p.timestamp) }))
        .sort((a, b) => a.timestamp.localeCompare(b.timestamp));
      expect(positive).toEqual(oracle);
      expect(body.result.data.reduce((n, p) => n + (p.primary_traffic ?? 0), 0)).toBe(selection.indexes.length);
      if (selection.indexes.length) {
        const average = positive.reduce((n, p) => n + p.value! * p.primary_traffic!, 0) / selection.indexes.length;
        expect(average).toBe(selection.indexes.length === 2 ? 50 : selection.indexes[0] === 0 ? 20 : 80);
      } else {
        expect(body.result.data.filter(p => p.value !== null && p.value !== 0)).toEqual([]);
      }
      await expect(targetPage.getByTestId('graph-metric-picker-trigger')).toHaveText(f.name, { timeout: UI_READY });
      if (!selection.indexes.length) {
        // A range whose every bucket is empty shows PrimaryGraph's empty state,
        // not a flat line.
        await expect(targetPage.getByText('No data available for this time range').first()).toBeVisible({ timeout: UI_READY });
        await expect(targetPage.locator('.apexcharts-canvas')).toHaveCount(0, { timeout: UI_READY });
        await testInfo.attach(`graph-ui-${f.key}-${selection.label}`, { body: await targetPage.screenshot(), contentType: 'image/png' });
        return;
      }
      await expect(targetPage.locator('.apexcharts-canvas').first()).toBeVisible({ timeout: UI_READY });
      // Real rendered chart/tooltip, not Apex's internal series state. PrimaryGraph
      // tooltip's first series uses toFixed(2); UUID eval metrics have unit="".
      // These source-pinned Apex DOM locators still require author's live proof.
      if (positive.length) {
        const bars = targetPage.locator('.apexcharts-bar-series .apexcharts-bar-area');
        const visibleValues: string[] = [];
        for (const bar of await bars.all()) {
          if (Number(await bar.getAttribute('val')) <= 0) continue;
          await bar.hover();
          const tooltip = targetPage.locator('.apexcharts-tooltip.apexcharts-active .apexcharts-tooltip-text-y-value').first();
          await expect(tooltip).toBeVisible({ timeout: UI_READY });
          visibleValues.push((await tooltip.innerText()).trim());
        }
        expect(visibleValues.sort()).toEqual(positive.map(p => p.value!.toFixed(2)).sort());
      }
      await testInfo.attach(`graph-ui-${f.key}-${selection.label}`, { body: await targetPage.screenshot(), contentType: 'image/png' });
    };

    // Native picker/filter driver scoped to this domain. No manufactured browser
    // requests: match the real wire, then replay that exact read for API parity.
    const applySelection = async (targetPage: Page, f: Family, selection: Selection, graph: boolean, soft = false) => {
      const check = soft ? expect.soft : expect;
      const targetTraceCells = traceCellsOf(targetPage);
      await targetPage.getByRole('button', { name: 'Filter', exact: true }).click();
      await targetPage.getByRole('button', { name: 'Property', exact: true }).first().click();
      await targetPage.getByPlaceholder('Search properties...').fill(f.name);
      await targetPage.locator(`[data-filter-property-option="${f.configId}"]`).click();
      const wanted = { col_type: 'EVAL_METRIC', filter_type: f.catalogType === 'SCORE' ? 'number' : 'text',
        filter_op: selection.op, filter_value: selection.value };
      const matches = (outgoing: Request) => {
        const filter = requestFilters(outgoing).find(item => item.column_id === f.configId);
        return filter?.filter_config.filter_op === selection.op &&
          JSON.stringify(filter.filter_config.filter_value) === JSON.stringify(selection.value);
      };
      const listReady = targetPage.waitForResponse(r => new URL(r.url()).pathname === LIST &&
        r.request().method() !== 'OPTIONS' && matches(r.request()), { timeout: UI_READY });
      const graphReady = graph ? targetPage.waitForResponse(async r => new URL(r.url()).pathname === GRAPH &&
        r.request().method() === 'POST' && r.request().postDataJSON().req_data_config.id === f.configId &&
        matches(r.request()) && r.ok() && (await r.json()).result.query_complete === true, { timeout: UI_READY }) : null;
      if (f.catalogType === 'SCORE') {
        const operator = targetPage.getByRole('combobox').filter({ hasText: 'equals' });
        if (selection.op !== 'equals') {
          await operator.click();
          await targetPage.getByRole('option', { name: selection.op === 'between' ? 'between' : 'greater than', exact: true }).click();
        }
        if (selection.op === 'between') {
          await targetPage.getByPlaceholder('Min', { exact: true }).fill(String((selection.value as number[])[0]));
          await targetPage.getByPlaceholder('Max', { exact: true }).fill(String((selection.value as number[])[1]));
        } else await targetPage.getByPlaceholder('Value', { exact: true }).fill(String(selection.value));
      } else {
        await targetPage.locator(`[data-filter-value-trigger="${f.configId}"]`).click();
        await expect.poll(async () => (await targetPage.locator('[data-filter-value-option][role="checkbox"]').allTextContents())
          .map(t => t.trim()).sort(), { timeout: UI_READY }).toEqual([...f.choices].sort());
        for (const value of selection.value as string[]) {
          await targetPage.getByPlaceholder('Search values...', { exact: true }).fill(value);
          const role = f.choices.includes(value) ? '[role="checkbox"]' : '';
          // TraceFilterPanel.showCustomValueRow supports a minted zero-match value.
          await targetPage.locator(`[data-filter-value-option="${value}"]${role}`).click();
        }
        await targetPage.keyboard.press('Escape');
        await expect(targetPage.getByPlaceholder('Search values...')).toBeHidden({ timeout: UI_READY });
      }
      await targetPage.keyboard.press('Escape');
      await expect(targetPage.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden({ timeout: UI_READY });
      const response = await listReady;
      check(response.status()).toBe(200);
      const body = await response.json() as ListBody;
      const params = listParams(response.request());
      const applied = requestFilters(response.request()).find(item => item.column_id === f.configId)!;
      check(applied).toMatchObject({ column_id: f.configId, property_id: `eval_config:${f.configId}`,
        display_name: f.name, filter_config: wanted });
      const expectedIds = selection.indexes.map(i => seeds[i].traceId).sort();
      complete(body, soft);
      check(body.result.table.map(r => r.trace_id).sort()).toEqual(expectedIds);
      const [replay, , graphResponse] = await Promise.all([
        observeParityReplay(
          () => actor.api.post<ListBody>(LIST, params),
          phase => `parity-${f.key}-${selection.label}-${phase}`,
          attach,
          () => {
            const outgoing = response.request(), headers = outgoing.headers();
            const timing = outgoing.timing(), url = new URL(outgoing.url());
            // Public TestActor credentials only, compared in memory. ApiClient does
            // not expose its sent headers or successful response status/request ID;
            // actor equality is NOT evidence of replay wire-header equality.
            const scope = (value: string | undefined, expected: string) => ({
              // Request.headers() is a public but potentially incomplete view.
              present: value === undefined ? null : Boolean(value),
              equalsActor: value === undefined ? null : value === expected,
            });
            const payloadHash = createHash('sha256').update(canonicalParityJSON(params)).digest('hex');
            return {
              payloadSHA256: payloadHash, replayPayloadSHA256: payloadHash,
              payloadEqualityBasis: 'same_params_object_passed_to_ApiClient_post',
              method: 'POST', path: LIST,
              origin: new URL(actor.api.baseURL).origin === new URL(E2E.apiUrl).origin ? 'configured_api' : 'other',
              browser: {
                method: outgoing.method(), path: url.pathname === LIST ? LIST : 'unexpected_path',
                origin: url.origin === new URL(E2E.apiUrl).origin ? 'configured_api' : 'other',
                requestStartWallMs: timing.startTime >= 0 ? timing.startTime : null,
                responseEndOffsetMs: timing.responseEnd >= 0 ? timing.responseEnd : null,
                observedWallMs: Date.now(), observedMonotonicMs: performance.now(),
                status: response.status(),
                requestId: null, requestIdObservation: 'not_collected_header_values_omitted',
                scope: { authorization: scope(headers.authorization, `Bearer ${actor.tokens.access}`),
                  organization: scope(headers['x-organization-id'], actor.organizationId),
                  workspace: scope(headers['x-workspace-id'], actor.workspaceId) },
                ...parityResult(body, seeds.map(s => s.traceId)),
              },
              replayWire: { scopeEquality: 'unknown', status: null, requestId: null,
                instrumentationNeeded: 'ApiClient public send observation of status, request ID and in-memory scope equality; no private-header access' },
              // Only fixture-owned identities and the already checked selection.
              // Unknown values are omitted, never persisted from arbitrary wire data.
              syntheticRequest: {
                project_id: params.project_id === projectId ? projectId : null,
                page_number: Number.isSafeInteger(Number(params.page_number)) ? Number(params.page_number) : null,
                page_size: Number.isSafeInteger(Number(params.page_size)) ? Number(params.page_size) : null,
                cursorPresent: Boolean(params.cursor),
                filters: requestFilters(outgoing).filter(item => item.column_id === f.configId).map(item => ({
                  column_id: f.configId,
                  property_id: item.property_id === `eval_config:${f.configId}` ? item.property_id : null,
                  filter_config: JSON.stringify(item.filter_config) === JSON.stringify(wanted) ? wanted : {
                    col_type: item.filter_config.col_type === wanted.col_type ? wanted.col_type : null,
                    filter_type: item.filter_config.filter_type === wanted.filter_type ? wanted.filter_type : null,
                    filter_op: item.filter_config.filter_op === selection.op ? selection.op : null,
                    filter_value: JSON.stringify(item.filter_config.filter_value) === JSON.stringify(selection.value) ? selection.value : null,
                  },
                })),
                source: params.source === 'traces' ? 'traces' : null,
              },
              expectedIds,
            };
          },
          result => parityResult(result, seeds.map(s => s.traceId)),
        ),
        (soft ? expect.soft : expect).poll(async () => (await targetTraceCells.allTextContents()).map(t => t.trim()).sort(),
          { timeout: UI_READY }).toEqual(selection.indexes.map(i => rootNames[i]).sort()),
        graphReady ?? Promise.resolve(null),
      ]);
      complete(replay, soft);
      check(replay.result.table.map(r => r.trace_id).sort()).toEqual(expectedIds);
      await attach(`filter-${f.key}-${selection.label}`, { params, body, replay, expectedIds });
      if (graphResponse) await verifyGraph(targetPage, graphResponse, f, selection);
      await testInfo.attach(`filter-ui-${f.key}-${selection.label}`, { body: await targetPage.screenshot(), contentType: 'image/png' });
      await targetPage.getByRole('button', { name: 'Filter', exact: true }).click();
      await targetPage.getByRole('button', { name: 'Clear all', exact: true }).click();
      await expect(targetPage.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden({ timeout: UI_READY });
      return params;
    };

    // Every family's evaluation sits on the same two spans, and the native detail response carries
    // all of them. Open each span's detail once (one span per browser lane in parallel) and inspect
    // every family owned by this shard; the Evals tab search unmounts the prior family's row cleanly.
    await settleTuple([0, 1].map(async i => {
      const lanePage = i === 0 ? page : extraPage;
      for (const [index, f] of inspectedFamilies.entries()) {
        await test.step(`UI: ${childNames[i]} shows ${f.key} native result`, () =>
          inspectDetail(lanePage, f, seeds[i], childNames[i], f.expected[i], `${verdict} saw ${markers[i]}`, false, index > 0),
          { timeout: UI_READY });
      }
    }));

    // Run owned families' independent read-only catalog + filter-values
    // discovery checks upfront in one bounded 4-slot pool.
    await test.step('backend check 3: current catalog and values discovery', async () => {
      const discoveryCatalog = new Map<FamilyKey, CatalogBody>();
      const discoveryValues = new Map<FamilyKey, ValuesBody>();
      await runPool(inspectedFamilies.flatMap(f => [
        async () => {
          const catalog = await actor.api.post<CatalogBody>(METRICS, { source: 'traces', project_ids: projectId,
            cursor_mode: true, per_eval_config: true, category: 'eval_metric', search: f.name, page_size: 25 });
          expect(catalog.result).toMatchObject({ has_more: false, next_cursor: null, query_complete: true, query_status: 'complete' });
          expect(catalog.result.metrics.map(m => ({ property_id: m.property_id, name: m.name,
            display_name: m.display_name, output_type: m.output_type }))).toEqual([{ property_id: `eval_config:${f.configId}`,
            name: f.configId, display_name: f.name, output_type: f.catalogType }]);
          discoveryCatalog.set(f.key, catalog);
        },
        async () => {
          const values = await actor.api.post<ValuesBody>(VALUES, { source: 'traces', project_ids: projectId,
            property_id: `eval_config:${f.configId}`, page_size: 25 });
          expect(values.result).toMatchObject({ has_more: false, next_cursor: null, query_complete: true, query_status: 'complete' });
          expect(values.result.values.map(v => v.value).sort()).toEqual([...f.choices].sort());
          discoveryValues.set(f.key, values);
        },
      ]), 4, task => task());
      for (const f of inspectedFamilies) {
        await attach(`catalog-${f.key}`, { catalog: discoveryCatalog.get(f.key), values: discoveryValues.get(f.key) });
      }
    }, { timeout: UI_READY });

    const positiveByKey = new Map<FamilyKey, { family: Family; params: Record<string, string | number>; ids: string[] }>();
    const selectionsFor = (f: Family, captureBothOnly: boolean): Selection[] => {
      if (captureBothOnly) {
        return [{ label: 'both', op: 'between', value: [20, 80], indexes: [0, 1] }];
      }
      return f.catalogType === 'SCORE' ? [
        { label: 'A', op: 'equals', value: 20, indexes: [0] },
        { label: 'B', op: 'greater_than', value: 50, indexes: [1] },
        { label: 'both', op: 'between', value: [20, 80], indexes: [0, 1] },
        { label: 'none', op: 'equals', value: 50, indexes: [] },
      ] : [
        { label: 'A', op: 'in', value: [f.key === 'pf' ? 'Passed' : alpha], indexes: [0] },
        { label: 'B', op: 'in', value: [f.key === 'pf' ? 'Failed' : gamma], indexes: [1] },
        { label: 'both', op: 'in', value: f.key === 'pf' ? ['Passed', 'Failed'] : [alpha, gamma], indexes: [0, 1] },
        { label: 'none', op: 'in', value: [f.key === 'choice' ? beta : missing], indexes: [] },
      ];
    };
    type LaneJob = { family: Family; verifyGraph: boolean; captureBothOnly: boolean };
    const runFamilyLane = async (targetPage: Page, jobs: LaneJob[]) => {
      const targetTraceCells = traceCellsOf(targetPage);
      await targetPage.goto(traceURL(), { waitUntil: 'domcontentloaded' });
      await expect.poll(async () => (await targetTraceCells.allTextContents()).map(t => t.trim()).sort(), { timeout: UI_READY })
        .toEqual([...rootNames].sort());
      for (const [jobIndex, job] of jobs.entries()) {
        const f = job.family;
        if (job.verifyGraph) {
          await test.step(`UI: select ${f.key} as the real graph metric`, async () => {
            const ready = targetPage.waitForResponse(async r => new URL(r.url()).pathname === GRAPH && r.request().method() === 'POST' &&
              r.request().postDataJSON().req_data_config.id === f.configId && r.ok() &&
              (await r.json()).result.query_complete === true, { timeout: UI_READY });
            await targetPage.getByTestId('graph-metric-picker-trigger').click();
            await targetPage.getByPlaceholder('Search metrics...').fill(f.name);
            await targetPage.getByRole('button', { name: f.name, exact: true }).click();
            await verifyGraph(targetPage, await ready, f, { label: 'unfiltered', op: '', value: [], indexes: [0, 1] });
          }, { timeout: UI_READY });
        }
        for (const selection of selectionsFor(f, job.captureBothOnly)) {
          await test.step(`backend check 3: ${f.key} ${selection.label} exact native matches`, async () => {
            const params = await applySelection(targetPage, f, selection, job.verifyGraph);
            if (selection.label === 'both') positiveByKey.set(f.key, { family: f, params, ids: seeds.map(s => s.traceId).sort() });
          }, { timeout: UI_READY });
        }
        if (jobIndex < jobs.length - 1) {
          // Reload only when graph metric state must reset; otherwise applySelection
          // already cleared filters via Clear all, so wait for the unfiltered rows.
          if (job.verifyGraph) await targetPage.reload({ waitUntil: 'domcontentloaded' });
          await expect.poll(async () => (await targetTraceCells.allTextContents()).map(t => t.trim()).sort(), { timeout: UI_READY })
            .toEqual([...rootNames].sort());
        }
      }
    };
    if (mode === 'scores') {
      // Run score and scored_choice on separate isolated browser contexts in parallel.
      const byKey = (key: FamilyKey) => families.find(f => f.key === key)!;
      await settleTuple([
        runFamilyLane(page, [{ family: byKey('score'), verifyGraph: true, captureBothOnly: false }]),
        runFamilyLane(extraPage, [{ family: byKey('scored_choice'), verifyGraph: true, captureBothOnly: false }]),
      ]);
      return;
    }

    // Balance choices-and-invalid lanes: lane 0 runs pass/fail (4 filters) plus
    // the single browser-captured 'both' filter for score/scored_choice needed
    // by check 4's exclusion replays (6 filters total); lane 1 runs choice +
    // multi (8 filters total). Full score/scored_choice graphs & sweeps run in
    // catalog-result-types.spec.ts.
    const byKey = (key: FamilyKey) => families.find(f => f.key === key)!;
    await settleTuple([
      runFamilyLane(page, [
        { family: byKey('pf'), verifyGraph: false, captureBothOnly: false },
        { family: byKey('score'), verifyGraph: false, captureBothOnly: true },
        { family: byKey('scored_choice'), verifyGraph: false, captureBothOnly: true },
      ]),
      runFamilyLane(extraPage, [
        { family: byKey('choice'), verifyGraph: false, captureBothOnly: false },
        { family: byKey('multi'), verifyGraph: false, captureBothOnly: false },
      ]),
    ]);
    const positiveRequests = families.map(f => positiveByKey.get(f.key)!);

    await test.step('backend check 4: malformed and every semantic-invalid family are terminal errors', async () => {
      // Same public executor, no manufactured output and no API substitute for UI.
      // The malformed run and the semantic-invalid run share no state: different seeds, configs and
      // tasks. They are issued together; each task still waits for its own terminal status.
      const malformedRun = async () => {
        const malformedTemplate = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
          name: `${prefix}-malformed`, eval_type: 'llm', model: mockModel.model,
          instructions: `Reply with exactly this JSON: {"explanation":"${verdict} saw {{marker}}"}`,
          output_type: 'pass_fail', pass_threshold: 0.5, choice_scores: null,
          check_internet: false, error_localizer_enabled: false,
        })).result.id;
        const malformedConfig = await createConfig(malformedTemplate, `${prefix}-malformed`, { marker: 'eval3_marker' });
        await attach('malformed-definition', { templateId: malformedTemplate, configId: malformedConfig });
        const malformedTask = await createTask('malformed', [malformedConfig], [seeds[0]]);
        return { malformedTemplate, malformedConfig, malformedTask };
      };
      const invalidNames = [`${prefix}-invalid-unknown-child`, `${prefix}-invalid-empty-child`];
      // Send both OTLP traces sequentially before issuing backend template/config/task writes
      // so POST /v1/traces never contends with malformedRun for the 30s OTLP delivery budget.
      const invalidSeeds: SeededTrace[] = [];
      for (const i of [0, 1]) {
        invalidSeeds.push(await sendTrace(req, { collectorUrl: E2E.collectorUrl,
          apiKey: actor.apiKey, secretKey: actor.secretKey, projectName: prefix,
          rootName: `${prefix}-invalid-${i}-root`, childName: invalidNames[i],
          childAttributes: { ...Object.fromEntries(families.map(f => [f.attribute, f.invalidAnswers[i]])),
            eval3_marker: `invalid-${i}-${suffix}` } }));
        await attach(`invalid-source-${i}`, { seed: invalidSeeds[i], childName: invalidNames[i],
          inputs: Object.fromEntries(families.map(f => [f.attribute, f.invalidAnswers[i]])) });
      }
      const semanticRun = async () => {
        const invalidBindings = idBindings(invalidSeeds.map(s => s.traceId), 'String');
        await expect.poll(async () => (await probe.tdb<{ id: string }>(
          `SELECT id FROM spans FINAL WHERE project_id={p:UUID} AND trace_id IN (${invalidBindings.sql}) ORDER BY id`,
          { ...invalidBindings.params, p: projectId })).map(r => r.id), SEED_VISIBLE)
          .toEqual(invalidSeeds.flatMap(s => s.spanIds).sort());
        await Promise.all([0, 1].map(async i => {
          const source = await probe.tdb<{ project_id: string; trace_id: string; attributes: Record<string, unknown> }>(
            'SELECT project_id, trace_id, attributes FROM spans FINAL WHERE id={id:String} AND project_id={p:UUID}',
            { id: invalidSeeds[i].spanIds[1], p: projectId });
          expect(source).toHaveLength(1);
          expect(source[0].trace_id).toBe(invalidSeeds[i].traceId);
          expect(spanAttributes(source[0].attributes).attrs_string).toMatchObject({
            ...Object.fromEntries(families.map(f => [f.attribute, f.invalidAnswers[i]])), eval3_marker: `invalid-${i}-${suffix}` });
        }));
        return createTask('semantic-invalid', families.map(f => f.configId), invalidSeeds);
      };
      const [{ malformedTemplate, malformedConfig, malformedTask }, semanticTask] =
        await settleTuple([malformedRun(), semanticRun()]);
      const bad = await readPG([malformedTask, semanticTask]);
      await attach('invalid-postgres-actual', bad); // Capture actual success/error BEFORE assertions.
      expect.soft(bad.map(r => `${r.eval_task_id}:${r.custom_eval_config_id}:${r.observation_span_id}`).sort())
        .toEqual([`${malformedTask}:${malformedConfig}:${seeds[0].spanIds[1]}`,
          ...families.flatMap(f => invalidSeeds.map(s => `${semanticTask}:${f.configId}:${s.spanIds[1]}`))].sort());
      for (const row of bad) {
        // These are REQUIRED errors, not test.fail(), tolerated coercions, skips,
        // or alternate success expectations. Collect all actual family failures.
        expect.soft(row, `invalid ${row.custom_eval_config_id}/${row.observation_span_id}`).toMatchObject({
          status: 'errored', error: true, skipped_reason: null, target_type: 'span', trace_session_id: null,
          output_bool: null, output_float: null, output_str_list: [] });
        expect.soft(row.config_hash).toMatch(/^[a-f0-9]{64}$/);
        expect.soft(Boolean(row.error_message || row.eval_explanation), 'visible invalid-output error explanation').toBe(true);
      }
      // Mirror parity is independent of whether the semantic oracle passes: a
      // faithfully mirrored WRONG completed result must remain a release failure.
      await expect.poll(() => readMirror([malformedTask, semanticTask]), MIRROR_DONE).toEqual(bad);
      await attach('invalid-mirror-actual', await readMirror([malformedTask, semanticTask]));
      await clusteringEvidence('after-invalid');

      await test.step('API: invalid traces never enter a former valid result set', async () => {
        // Reuse the exact union/range requests captured from supported native UI.
        // New invalid trace IDs may NEVER enter the former valid result set.
        // Flatten all 10 read-only exclusion reads into one bounded 4-slot pool.
        const exclusionTasks = positiveRequests.flatMap(saved => {
          // TraceFilterPanel STRING_OPS/NUMBER_OPS + query_builders/filters.py:
          // the public is_not_null predicate covers ANY successful typed value,
          // including an invalid scored choice incorrectly coerced to zero.
          // This extra API assertion is explicitly source-pinned, not advertised
          // as a browser-captured action; the positive wire above IS captured.
          const broadFilters = (JSON.parse(String(saved.params.filters)) as Filter[]).map(filter =>
            filter.column_id === saved.family.configId ? { ...filter, filter_config: {
              ...filter.filter_config, filter_op: 'is_not_null', filter_value: null } } : filter);
          const broadParams = { ...saved.params, filters: JSON.stringify(broadFilters) };
          return [
            async () => {
              const replay = await actor.api.post<ListBody>(LIST, saved.params);
              complete(replay, true);
              expect.soft(replay.result.table.map(r => r.trace_id).sort(), saved.family.key).toEqual(saved.ids);
              await attach(`invalid-exclusion-${saved.family.key}`, { params: saved.params, replay, expectedIds: saved.ids });
            },
            async () => {
              const broad = await actor.api.post<ListBody>(LIST, broadParams);
              complete(broad, true);
              expect.soft(broad.result.table.map(r => r.trace_id).sort(), `${saved.family.key}: no successful invalid value of ANY magnitude`)
                .toEqual(saved.ids);
              await attach(`invalid-nonnull-exclusion-${saved.family.key}`, { provenance: 'source-pinned API predicate',
                params: broadParams, body: broad, expectedIds: saved.ids });
            },
          ];
        });
        await runPool(exclusionTasks, 4, task => task());
      }, { timeout: UI_READY });

      // Run the malformed UI lane (page) and the semantic-invalid detail lane
      // (extraPage) concurrently on their isolated browser contexts.
      const malformed: Family = { ...families[0], key: 'pf', name: `${prefix}-malformed`,
        templateId: malformedTemplate, configId: malformedConfig };
      await settleTuple([
        (async () => {
          await test.step('UI: malformed Error', () =>
            inspectDetail(page, malformed, seeds[0], childNames[0], null, null, true), { timeout: UI_READY });
          await test.step('UI: no successful malformed filter match', async () => {
            await page.goto(traceURL(), { waitUntil: 'domcontentloaded' });
            await applySelection(page, malformed, { label: 'malformed-no-success', op: 'in', value: ['Passed', 'Failed'], indexes: [] }, false, true);
          }, { timeout: UI_READY });
        })(),
        (async () => {
          for (const i of [0, 1]) for (const [index, f] of families.entries()) {
            await test.step(`UI: ${invalidNames[i]} shows ${f.key} as Error`, () =>
              inspectDetail(extraPage, f, invalidSeeds[i], invalidNames[i], null, null, true, index > 0, i > 0 && index === 0),
              { timeout: UI_READY });
          }
        })(),
      ]);
    });
  } finally {
    // Preserve background evidence even if a native UI assertion stops the flow.
    // An unavailable read is itself evidence, not an excuse to claim no dispatch.
    try { await clusteringEvidence('final'); }
    catch (error) { await attach('clustering-evidence-unavailable', { error: String(error), qualified: false }); }
    await Promise.allSettled([extraContext?.close()]);
    await req.dispose();
  }
}

// Diagnostic-only helpers. They never interpret a result for an assertion, send
// a second request, or suppress/replace the error from the existing replay.
function canonicalParityJSON(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalParityJSON).join(',')}]`;
  if (value !== null && typeof value === 'object') return `{${Object.entries(value)
    .sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0).map(([key, item]) => `${JSON.stringify(key)}:${canonicalParityJSON(item)}`).join(',')}}`;
  return JSON.stringify(value) ?? 'null';
}

function parityResult(body: ListBody, ownedIds: string[]) {
  const metadata = body.result?.metadata;
  const ids = Array.isArray(body.result?.table) ? body.result.table.map(row => row.trace_id) : [];
  const flag = (value: unknown) => typeof value === 'boolean' ? value : null;
  return {
    nativeIds: ids.filter(id => ownedIds.includes(id)).sort(),
    unownedIdCount: ids.filter(id => !ownedIds.includes(id)).length,
    tablePresent: Array.isArray(body.result?.table),
    completion: { has_more: flag(metadata?.has_more), next_cursor_present: Boolean(metadata?.next_cursor),
      query_complete: flag(metadata?.query_complete),
      query_status: ['complete', 'partial', 'error'].includes(metadata?.query_status) ? metadata.query_status : null,
      query_error_present: metadata?.query_error_code == null ? false : true,
      total_rows_is_lower_bound: flag(metadata?.total_rows_is_lower_bound) },
  };
}

async function observeParityReplay<T>(send: () => Promise<T>, name: (phase: string) => string,
  attach: (name: string, value: unknown) => Promise<void>, describe: () => Record<string, unknown>,
  project: (result: T) => Record<string, unknown>): Promise<T> {
  let context: Record<string, unknown>;
  try { context = describe(); } catch { context = { projectionUnavailable: true }; }
  let attachmentFailed = false;
  const write = async (phase: string, event: Record<string, unknown>) => {
    try {
      let value = { schemaVersion: 1, ...context, ...event, attachmentFailed, truncated: false };
      if (Buffer.byteLength(JSON.stringify(value), 'utf8') > 64 * 1024) {
        // Only the nonessential projection is discarded; no test input, result
        // or assertion is truncated. The terminal category/timing survives.
        const { result: _result, ...essential } = event;
        value = { schemaVersion: 1, ...essential, attachmentFailed, truncated: true,
          projectionOmitted: 'diagnostic_size_limit' } as typeof value;
      }
      await attach(name(phase), value);
    } catch { attachmentFailed = true; } // Diagnostic I/O must never mask send().
  };
  await write('before', { state: 'replay_not_started', wallMs: Date.now(), monotonicMs: performance.now() });
  const startedWallMs = Date.now(), startedMonotonicMs = performance.now();
  let terminal: Record<string, unknown> = { state: 'replay_call_pending' };
  try {
    const result = await send();
    terminal = { state: 'replay_body_returned', httpStatus: null,
      httpStatusUnavailable: 'ApiClient returns body only' };
    try { terminal.result = project(result); } catch { terminal.resultProjectionUnavailable = true; }
    return result;
  } catch (error) {
    // Read messages only to classify in memory; never attach an Error, message,
    // stack, Playwright call log, response body, credential or credential hash.
    terminal = { state: 'replay_threw', transportStage: 'unknown_inside_ApiClient',
      httpStatus: null, errorCategory: 'unclassified' };
    try {
      const message = error instanceof Error ? error.message : '';
      terminal.httpStatus = error instanceof ApiError ? error.status : null;
      terminal.errorCategory = /socket hang up/i.test(message) ? 'socket_hang_up'
        : /ECONNRESET/i.test(message) ? 'connection_reset'
        : /ECONNREFUSED/i.test(message) ? 'connection_refused'
        : /timeout|timed out/i.test(message) ? 'timeout'
        : error instanceof ApiError ? 'http_error' : 'unclassified';
    } catch { /* Even a failing diagnostic property getter cannot replace error. */ }
    throw error;
  } finally {
    const endedMonotonicMs = performance.now();
    await write('finally', { ...terminal, startedWallMs, startedMonotonicMs,
      endedWallMs: Date.now(), endedMonotonicMs, elapsedMs: endedMonotonicMs - startedMonotonicMs });
  }
}
