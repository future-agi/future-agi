import { test, expect } from '../../lib/scope-actors';
import type { BrowserContext, Page, Request, Response } from '@playwright/test';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { readJsonWithin } from '../../lib/response-body';

// TracesDrawer/useAnswers.js + api/scores/scores.js; model_hub/serializers/scores.py.
const SCORES = '/model-hub/scores/';
// model_hub/serializers/{develop_annotations,annotation_queues}.py.
const LABELS = '/model-hub/annotations-labels/';
const QUEUES = '/model-hub/annotation-queues/';
// Session-grid.buildParams -> trace_session.list_sessions -> SessionListQueryBuilderV2.
const LIST = '/tracer/trace-session/list_sessions/';
// ObserveToolbar: definitions use traces; annotation values use sessions.
const METRICS = '/tracer/dashboard/metrics/';
const VALUES = '/tracer/dashboard/filter_values/';
const UI_READY = 60_000; // README Writing a flow: browser readiness, not CDC.
// Same 180s CDC budget as POLL.CDC_VISIBLE, polled sooner: the mirror lands in ~7-12s here.
const CDC = { timeout: POLL.CDC_VISIBLE.timeout, intervals: [1000, 2000] };
// Bound read-only API sweeps at 4 and write/DELETE mutations at 2 so concurrent
// Playwright workers never saturate ClickHouse's 10-slot semaphore or Granian.
const READ_CONCURRENCY = 4;
const WRITE_CONCURRENCY = 2;

async function mapLimit<T, R>(
  items: readonly T[],
  limit: number,
  fn: (item: T, index: number) => Promise<R>,
): Promise<R[]> {
  const out = new Array<R>(items.length);
  let next = 0;
  let failed = false;
  const settled = await Promise.allSettled(
    Array.from({ length: Math.min(limit, items.length) }, async () => {
      while (!failed) {
        const index = next++;
        if (index >= items.length) return;
        try {
          out[index] = await fn(items[index], index);
        } catch (error) {
          failed = true;
          throw error;
        }
      }
    }),
  );
  const rejected = settled.find((s): s is PromiseRejectedResult => s.status === 'rejected');
  if (rejected) throw rejected.reason;
  return out;
}
type Value = { value: number | string } | { rating: number } | { text: string } | { selected: string[] };
type Label = { id: string; name: string; type: string; settings: Record<string, unknown>;
  old: Value; next: Value; filter: [string | number, string | number]; choices: string[] };
type Session = { project_id: string; trace_session_id: string; external_session_id: string };
type Score = { id: string; label_id: string; source_type: string; trace_session_id: string;
  trace_id: string | null; observation_span_id: string | null; call_execution_id: string | null;
  prototype_run_id: string | null; dataset_row_id: string | null; tracer_project_id: string;
  organization_id: string; workspace_id: string; annotator_id: string; queue_item_id: string;
  score_source: string; value: Value; value_history: { value: Value; at: string }[];
  deleted: number; has_delete_timestamp: number };
type ScoreApi = { id: string; label_id: string; source_type: string; source_id: string;
  queue_item: string; queue_id: string; value: Value; value_history: Score['value_history'] };
type Filter = { column_id: string; property_id?: string; filter_config: {
  col_type: string; filter_type: string; filter_op: string; filter_value: unknown } };
type ListPage = { result: { table: { session_id: string; project_id: string; total_traces_count: number }[];
  metadata: { has_more: boolean; next_cursor: string | null; query_complete: boolean;
    query_status: string; query_error_code: string | null; total_rows_is_lower_bound: boolean } } };
// trace_session._empty_session_list_response: a workspace with no projects skips CH entirely.
type EmptyWorkspacePage = { result: { table: never[]; metadata: { total_rows: number } } };
type MetricsPage = { result: { metrics: { property_id: string; output_type: string }[] } };
type ValuePage = { result: { values: { value: string; label: string }[]; has_more: boolean; next_cursor: string | null } };
type Params = Record<string, string | number | boolean>;

// buildApiFilterFromPanelRow + metricToTraceFilterProperty: exact native wire.
const expectedConfig = (label: Label, wanted: 0 | 1) => {
  const filterType = ['numeric', 'star'].includes(label.type) ? 'number'
    : label.type === 'thumbs_up_down' ? 'thumbs' : label.type;
  return { col_type: 'ANNOTATION', filter_type: filterType, filter_op: label.type === 'text' ? 'in' : 'equals',
    filter_value: label.type === 'text' ? [label.filter[wanted]] : label.filter[wanted] };
};

// Replaces the label's old filter value with its new one inside a captured
// UI request, keeping each value's wire type. Fails unless exactly one value
// was replaced, so a changed filter shape cannot turn the check into a no-op.
function swapFilterValue(params: Params, label: Label) {
  const [from, to] = label.filter;
  let replaced = 0;
  const swap = (value: unknown): unknown => {
    if (Array.isArray(value)) return value.map(swap);
    if ((typeof value === 'string' || typeof value === 'number') && String(value) === String(from)) {
      replaced += 1;
      return typeof value === 'number' ? Number(to) : String(to);
    }
    return value;
  };
  const filters = (JSON.parse(String(params.filters)) as Filter[]).map(f => f.column_id !== label.id ? f
    : { ...f, filter_config: { ...f.filter_config, filter_value: swap(f.filter_config.filter_value) } });
  if (replaced !== 1) throw new Error(`expected one filter value ${String(from)} to swap for ${label.name}, `
    + `replaced ${replaced}: ${String(params.filters)}`);
  return { ...params, filters: JSON.stringify(filters) };
}

test('ANNOT-E2E-004: corrected session annotations match only current authorized sessions', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ANNOT-E2E-004', area: 'annotations',
    userGoal: 'Submit and correct all six native session annotations, then find only sessions with current, authorized scores',
    steps: ['ingest two sessions and a same-named sibling-project session; configure six projectless labels on the default queue',
      'open the session, press Annotate and answer all six labels, each saved by itself as it is given',
      'discover configured choices and select each annotation in the real session filter',
      'open the answers again and correct the same scores, replay each UI-built filter through the list API with the old and new value, and select the corrected multi-choice value in the real session filter',
      'verify sibling-project and explicit organization/workspace isolation',
      'soft-delete only the synthetic scores through the public endpoint and reload the retained session filter'],
    backendChecks: [
      'exact cohort grouping, scoped projectless labels/default queue and unchanged source telemetry',
      'six UI-created Scores have exact session, label, annotator, queue, tenant and typed values; trace/span references are null',
      'latest ClickHouse Scores equal exact Postgres identities and typed state',
      'definition choices and actual UI/list results agree for every annotation type; after the correction the list API matches only the new value for every type, and the UI-built multi-choice filter equals the replayed one',
      'correction preserves Score IDs; the history holds every value given before, in order, with the previous one at its own time',
      'public soft deletion excludes retained predicates without changing source spans',
      'sibling project, owner B organization and owner A explicit other workspace cannot read target Scores/catalog/results',
    ],
  }),
}, async ({ browser, request, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  // Approved ANNOT002/003 target batch: 780s + 180s public-deletion CDC.
  // 2*SPAN_VISIBLE(15) + 3*CDC_VISIBLE(180) + 6*UI_READY(60) + 30 headroom = 960s.
  // Each CDC barrier covers all six labels together, never one budget per type.
  test.setTimeout(960_000);
  const prefix = `e2e-annot4-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const actor = scopes.ownerA;
  const owner = scopes.owners.find(a => a.organizationId === actor.organizationId)!;
  const siblingName = `${prefix}-sibling`;
  const shared = `${prefix}-shared`;
  const other = `${prefix}-other`;
  const seeds: (Awaited<ReturnType<typeof sendTrace>> & { session: string })[] = [];
  // converter.go:newSpanIdentity; existing OBS-E2E-006 grouping shape. No Score seeds.
  for (const [projectName, session] of [[prefix, shared], [prefix, shared], [prefix, other], [siblingName, shared]]) {
    const attrs = { 'session.id': session, 'user.id': `${prefix}-user` };
    seeds.push({ session, ...await sendTrace(request, { collectorUrl: E2E.collectorUrl,
      apiKey: owner.apiKey, secretKey: owner.secretKey, projectName,
      rootName: `${prefix}-root-${seeds.length}`, childName: `${prefix}-child-${seeds.length}`,
      resourceAttributes: { project_type: 'observe' }, rootAttributes: attrs, childAttributes: attrs }) });
  }
  await testInfo.attach('seeded-sessions', { body: JSON.stringify(seeds), contentType: 'application/json' });
  // server.go:handleHTTPTraces awaits StampResourceAttrs -> ResolveProjectsForKey ->
  // pgresolver.GetOrCreateProject's PG INSERT/RETURNING before enqueue/HTTP 200.
  // Only CH delivery is batched; a missing project here is not ingestion lag.
  const projects = await probe.pg<{ id: string; name: string }>(
    'SELECT id, name FROM tracer_project WHERE name = ANY($1) AND organization_id = $2 AND workspace_id = $3',
    [[prefix, siblingName], actor.organizationId, actor.workspaceId]);
  expect(projects.map(p => p.name).sort()).toEqual([prefix, siblingName].sort());
  const projectId = projects.find(p => p.name === prefix)!.id;
  const siblingId = projects.find(p => p.name === siblingName)!.id;
  const projectParams = { p: projectId, q: siblingId };
  const readSessions = () => probe.ch<Session>(`SELECT project_id, trace_session_id, external_session_id
    FROM trace_sessions FINAL WHERE project_id IN ({p:UUID}, {q:UUID}) AND is_deleted = 0
    ORDER BY project_id, trace_session_id`, projectParams);
  let sessions: Session[] = [];
  await test.step('check 1: collector sessions and authoritative span grouping', async () => {
    await expect.poll(async () => {
      sessions = await readSessions();
      return sessions.map(s => `${s.project_id}:${s.external_session_id}`).sort();
    }, POLL.SPAN_VISIBLE).toEqual([`${projectId}:${shared}`, `${projectId}:${other}`, `${siblingId}:${shared}`].sort());
    expect(new Set(sessions.map(s => s.trace_session_id)).size).toBe(3);
    const expected = seeds.flatMap(seed => seed.spanIds.map(id => {
      const p = seed.projectName === prefix ? projectId : siblingId;
      return { id, trace_id: seed.traceId, project_id: p,
        trace_session_id: sessions.find(s => s.project_id === p && s.external_session_id === seed.session)!.trace_session_id };
    })).sort((a, b) => a.id.localeCompare(b.id));
    await expect.poll(() => probe.ch(`SELECT id, trace_id, project_id, trace_session_id
      FROM spans FINAL WHERE project_id IN ({p:UUID}, {q:UUID}) ORDER BY id`, projectParams), POLL.SPAN_VISIBLE).toEqual(expected);
    await testInfo.attach('scoped-source-identities', { body: JSON.stringify({ projects, sessions, expected,
      organizationId: actor.organizationId, workspaceId: actor.workspaceId }), contentType: 'application/json' });
  });
  const sessionId = sessions.find(s => s.project_id === projectId && s.external_session_id === shared)!.trace_session_id;
  const siblingSessionId = sessions.find(s => s.project_id === siblingId)!.trace_session_id;
  const initialGrid = sessions.filter(s => s.project_id === projectId).map(s => s.trace_session_id).sort();
  const readSource = () => probe.ch('SELECT * FROM spans FINAL WHERE project_id IN ({p:UUID}, {q:UUID}) ORDER BY id', projectParams);
  const sourceBefore = await readSource();
  await testInfo.attach('source-spans-before', { body: JSON.stringify(sourceBefore), contentType: 'application/json' });
  // Same native settings/value objects as ANNOT002/003; LabelInput + AnnotationsLabels.validate_settings.
  const definitions: Omit<Label, 'id'>[] = [
    { name: `${prefix}-numeric`, type: 'numeric', settings: { min: 0, max: 100, step_size: 1, display_type: 'slider' },
      old: { value: 25 }, next: { value: 75 }, filter: [25, 75], choices: [] },
    { name: `${prefix}-star`, type: 'star', settings: { no_of_stars: 5 },
      old: { rating: 2 }, next: { rating: 4 }, filter: [2, 4], choices: ['1', '2', '3', '4', '5'] },
    { name: `${prefix}-text`, type: 'text', settings: { placeholder: `${prefix}-text-input`, min_length: 0, max_length: 500 },
      old: { text: `${prefix}-old` }, next: { text: `${prefix}-new` }, filter: [`${prefix}-old`, `${prefix}-new`], choices: [] },
    { name: `${prefix}-thumbs`, type: 'thumbs_up_down', settings: {},
      old: { value: 'up' }, next: { value: 'down' }, filter: ['thumbs_up', 'thumbs_down'], choices: ['thumbs_up', 'thumbs_down'] },
    ...[false, true].map(multi => {
      const options = ['alpha', 'beta', 'gamma'].map(v => `${prefix}-${multi ? 'multi' : 'single'}-${v}`);
      return { name: `${prefix}-${multi ? 'multi' : 'single'}`, type: 'categorical',
        settings: { multi_choice: multi, options: options.map(label => ({ label })), auto_annotate: false, rule_prompt: '', strategy: null },
        old: { selected: multi ? [options[0], options[2]] : [options[0]] }, next: { selected: [options[1]] },
        filter: [options[0], options[1]] as [string, string], choices: options };
    }),
  ];
  const labels: Label[] = await mapLimit(definitions, WRITE_CONCURRENCY, async definition => {
    // Omit project (serializer does not accept null): forces score-backed fixed-project discovery.
    const created = await actor.api.post<{ result: { id: string } }>(LABELS, {
      name: definition.name, type: definition.type, settings: definition.settings, allow_notes: false });
    return { ...definition, id: created.result.id };
  });
  const queue = (await actor.api.post<{ result: { queue: { id: string; name: string; is_default: boolean } } }>(
    `${QUEUES}get-or-create-default/`, { project_id: projectId })).result.queue;
  await mapLimit(labels, WRITE_CONCURRENCY, async label => {
    await actor.api.post(`${QUEUES}${queue.id}/add-label/`, { label_id: label.id });
  });
  const labelIds = labels.map(l => l.id).sort();
  await testInfo.attach('annotation-identities', { body: JSON.stringify({ labels, queue, sessionId,
    projectId, siblingId, siblingSessionId, annotatorId: actor.userId,
    organizationId: actor.organizationId, workspaceId: actor.workspaceId }), contentType: 'application/json' });
  await test.step('check 1: exact projectless definitions and default queue', async () => {
    const [labelRows, queueRows, queueLabelRows] = await Promise.all([
      probe.pg(`SELECT id, name, type, settings, project_id, organization_id, workspace_id
        FROM model_hub_annotationslabels WHERE id = ANY($1) AND deleted = false ORDER BY id::text`, [labelIds]),
      probe.pg(`SELECT id, project_id, organization_id, workspace_id, is_default
        FROM model_hub_annotationqueue WHERE id = $1 AND deleted = false`, [queue.id]),
      probe.pg('SELECT label_id FROM model_hub_annotationqueuelabel WHERE queue_id = $1 AND deleted = false ORDER BY label_id::text', [queue.id]),
    ]);
    expect(labelRows)
      .toEqual(labels.map(l => ({ id: l.id, name: l.name, type: l.type, settings: l.settings, project_id: null,
        organization_id: actor.organizationId, workspace_id: actor.workspaceId })).sort((a, b) => a.id.localeCompare(b.id)));
    expect(queueRows)
      .toEqual([{ id: queue.id, project_id: projectId, organization_id: actor.organizationId,
        workspace_id: actor.workspaceId, is_default: true }]);
    expect(queueLabelRows)
      .toEqual(labelIds.map(label_id => ({ label_id })));
  });
  const fields = `id, label_id, source_type, trace_session_id, tracer_project_id,
    organization_id, workspace_id, annotator_id, queue_item_id, score_source`;
  const otherRefs = ['trace_id', 'observation_span_id', 'call_execution_id', 'prototype_run_id', 'dataset_row_id'];
  const readPG = () => probe.pg<Score>(`SELECT ${fields}, ${otherRefs.join(', ')}, value, value_history,
    deleted::integer AS deleted, CASE WHEN deleted_at > to_timestamp(0) THEN 1 ELSE 0 END AS has_delete_timestamp
    FROM model_hub_score WHERE label_id = ANY($1) ORDER BY label_id::text`, [labelIds]);
  // CDC_MODEL_HUB_SCORE bootstraps nullable refs; existing PeerDB mirrors use
  // UUID zero / String empty for absent refs (verified via system.columns).
  // Normalize only alternate refs; the required session/tenant/Score IDs stay exact.
  const readCH = async () => (await probe.ch<Omit<Score, 'value' | 'value_history'> & { value: string; value_history: string }>(
    `SELECT ${fields}, ${otherRefs.map(f => `nullIf(toString(${f}), '${f === 'observation_span_id' ? '' : '00000000-0000-0000-0000-000000000000'}') AS ${f}`).join(', ')}, value, value_history,
      toUInt8(deleted) AS deleted, toUInt8(ifNull(deleted_at > toDateTime64(0, 6), 0)) AS has_delete_timestamp
     FROM model_hub_score FINAL WHERE label_id IN (${labelIds.map((_, i) => `{l${i}:UUID}`).join(', ')})
       AND _peerdb_is_deleted = 0 ORDER BY toString(label_id)`, Object.fromEntries(labelIds.map((id, i) => [`l${i}`, id]))))
    .map(s => ({ ...s, value: JSON.parse(s.value), value_history: JSON.parse(s.value_history) }));
  expect(await readPG()).toEqual([]);
  const context = await scopes.openContext(browser, actor);
  const page = await context.newPage();
  // Phase 0 filters the six labels through the real filter UI on two pages at
  // once: this page plus one extra context. Staying at 2 pages keeps 2 CI
  // workers within the 4-browser backend ceiling; separate contexts keep
  // persisted observe filters (localStorage) isolated.
  const laneContexts: BrowserContext[] = [];
  const lanePage = async () => {
    const lane = await scopes.openContext(browser, actor);
    laneContexts.push(lane);
    return lane.newPage();
  };
  // PrimaryGraph's session transport can disable the shared Reload control.
  // Keep its actual request/response alongside list evidence if that gate fails.
  // Synchronous metadata only: initial catalog failures survive navigation,
  // without response-body callbacks outliving the browser context.
  const catalogResponses: unknown[] = [];
  const graphResponses: unknown[] = [];
  const graphReads = new Set<Promise<void>>();
  // LLMTracingView Sessions navigation; TracesDrawer's existing semantic tablist.
  const url = `/dashboard/observe/${projectId}/sessions`;
  const drawer = page.locator('.MuiDrawer-paper:visible').filter({ has: page.getByRole('tablist', { name: 'session drawer tabs' }) });
  // Local assertion composition only; actor/probe/seeding capabilities remain in existing lib/.
  const paramsOf = (req: Request): Record<string, string | number | boolean> => req.method() === 'POST'
    ? req.postDataJSON() : Object.fromEntries(new URL(req.url()).searchParams);
  const complete = (body: ListPage) => expect(body.result.metadata).toMatchObject({ has_more: false,
    next_cursor: null, query_complete: true, query_status: 'complete', query_error_code: null, total_rows_is_lower_bound: false });
  // Same finite eight-page bound as OBS catalog-history-live-parity. Our cohort
  // fits one visible page; transport chunks may stop at the acquisition wall.
  const walkList = async (load: (cursor: string | undefined) => Promise<ListPage>) => {
    const pages: ListPage[] = [], table: ListPage['result']['table'] = [];
    const cursors = new Set<string>();
    let cursor: string | undefined;
    for (let hop = 0; hop < 8; hop++) {
      const body = await load(cursor), metadata = body.result.metadata;
      pages.push(body);
      table.push(...body.result.table);
      expect(new Set(table.map(row => row.session_id)).size).toBe(table.length);
      expect(typeof metadata.has_more).toBe('boolean');
      if (!metadata.has_more) {
        complete(body);
        return { pages, table };
      }
      expect(metadata.total_rows_is_lower_bound).toBe(true);
      expect(typeof metadata.query_complete).toBe('boolean');
      if (metadata.query_complete) {
        expect([metadata.query_status, metadata.query_error_code]).toEqual(['complete', null]);
      } else {
        expect(metadata.query_complete).toBe(false);
        expect(metadata.query_status).toBe('degraded');
        expect(['deadline_exceeded', 'query_budget_exceeded']).toContain(metadata.query_error_code);
      }
      expect(typeof metadata.next_cursor).toBe('string');
      expect(metadata.next_cursor!.length).toBeGreaterThan(0);
      expect(cursors.has(metadata.next_cursor!)).toBe(false);
      cursors.add(metadata.next_cursor!);
      cursor = metadata.next_cursor!;
    }
    throw new Error('Session list did not complete within eight cursor pages');
  };
  // listCursorPagination.requestParams drops the numbered offset on cursor hops.
  const cursorParams = (params: Record<string, string | number | boolean>, cursor: string | undefined) => {
    if (cursor === undefined) return params;
    const { page_number: _page, ...query } = params;
    return { ...query, cursor };
  };
  const readAPIList = (api: typeof actor.api, params: Record<string, string | number | boolean>) => {
    expect(params.cursor).toBeUndefined();
    return walkList(cursor => api.post<ListPage>(LIST, cursorParams(params, cursor)));
  };
  // Everything that watches one browser page: its list reads, grid rows and the
  // filter-through-the-UI pass. The main page and each lane page get their own.
  const makeUi = (p: Page) => {
    p.setDefaultTimeout(UI_READY);
    p.on('response', response => {
      if (new URL(response.url()).pathname !== METRICS || response.request().method() !== 'POST') return;
      if (catalogResponses.length < 100) catalogResponses.push({ endpoint: METRICS,
        method: 'POST', status: response.status() });
    });
    p.on('response', response => {
      if (new URL(response.url()).pathname !== '/tracer/trace-session/get_session_graph_data/') return;
      const read = (async () => {
        try {
          graphResponses.push({ status: response.status(), request: response.request().postDataJSON(),
            body: await readJsonWithin(response) });
        } catch (error) {
          graphResponses.push({ status: response.status(), error: String(error) });
        }
      })();
      graphReads.add(read);
      void read.finally(() => graphReads.delete(read));
    });
    const cells = p.locator('.ag-row [col-id="session_id"]:visible');
    const rowsInGrid = () => cells.evaluateAll(nodes => nodes.map(n => n.closest('.ag-row')!.getAttribute('row-id')).sort());
    // Session-grid's loadExactListPage follows opaque cursors before publishing a
    // visible page. Capture those actual browser reads; API replay is independent.
    const listResponses: Response[] = [];
    p.on('response', response => {
      if (new URL(response.url()).pathname === LIST && ['GET', 'POST'].includes(response.request().method()))
        listResponses.push(response);
    });
    const readUIList = async (first: Response) => {
      const initialParams = paramsOf(first.request());
      expect(initialParams.cursor).toBeUndefined();
      const started = Date.now();
      let position = listResponses.indexOf(first);
      expect(position).toBeGreaterThanOrEqual(0);
      return walkList(async cursor => {
        let response = first;
        if (cursor !== undefined) {
          const remaining = UI_READY - (Date.now() - started);
          expect(remaining).toBeGreaterThan(0);
          await expect.poll(() => listResponses.slice(position + 1)
            .find(candidate => paramsOf(candidate.request()).cursor === cursor), { timeout: remaining }).toBeDefined();
          response = listResponses.slice(position + 1)
            .find(candidate => paramsOf(candidate.request()).cursor === cursor)!;
          position = listResponses.indexOf(response);
        }
        expect(response.status()).toBe(200);
        expect(paramsOf(response.request())).toEqual(cursorParams(initialParams, cursor));
        return readJsonWithin<ListPage>(response);
      });
    };
    // Applies one annotation filter through the real filter UI on a loaded
    // Sessions page, checks the browser's list reads, the grid and an API replay,
    // and optionally clears the filter in-place so the next label reuses the SPA.
    const filterThroughUi = async (
      label: Label,
      phase: 0 | 1,
      wanted: 0 | 1,
      { navigate, clearAfter }: { navigate: boolean; clearAfter: boolean },
    ): Promise<Params> => {
      if (navigate) await p.goto(url, { waitUntil: 'domcontentloaded' });
      await p.getByRole('button', { name: 'Filter', exact: true }).click();
      const pickerDeadline = Date.now() + UI_READY;
      const pickerRemaining = () => {
        const remaining = pickerDeadline - Date.now();
        expect(remaining, 'catalog response/body/option share one UI_READY budget').toBeGreaterThan(0);
        return remaining;
      };
      const property = p.getByRole('button', { name: 'Property', exact: true }).filter({ visible: true });
      await expect(property).toHaveCount(1, { timeout: pickerRemaining() });
      await property.click({ timeout: pickerRemaining() });
      // TraceFilterPanel/useMetricsCatalog sends source/project_ids/search.
      // Do NOT match on status: a cache 503 must fail here, not as a missing option.
      const metricsReady = p.waitForResponse(response => {
        if (new URL(response.url()).pathname !== METRICS || response.request().method() !== 'POST') return false;
        const params = response.request().postDataJSON();
        return params.source === 'traces' && params.project_ids === projectId && params.search === label.name;
      }, { timeout: pickerRemaining() });
      const [catalogResponse] = await Promise.all([metricsReady,
        p.getByPlaceholder('Search properties...').fill(label.name, { timeout: pickerRemaining() })]);
      const receipt = { endpoint: METRICS, method: 'POST', status: catalogResponse.status(),
        request: { source: 'traces', project_ids: projectId, search: label.name },
        code: null as string | null, bodyRead: 'pending' };
      try {
        const body = await readJsonWithin<{ code?: unknown }>(catalogResponse, Math.min(10_000, pickerRemaining()));
        // Never attach arbitrary response text, headers or bearer credentials.
        receipt.code = body.code === 'service_unavailable' ? body.code : null;
        receipt.bodyRead = 'complete';
      } catch (error) {
        receipt.bodyRead = 'failed';
        throw error;
      } finally {
        await testInfo.attach(`browser-catalog-${label.id}-${phase}-${wanted}`,
          { body: JSON.stringify(receipt), contentType: 'application/json' });
      }
      expect(catalogResponse.status(), `${METRICS} ${receipt.code ?? ''}`).toBe(200);
      const option = p.locator(`[data-filter-property-option="${label.id}"][data-filter-property-category="annotation"]`);
      await expect(option).toHaveCount(1, { timeout: pickerRemaining() });
      await option.click({ timeout: pickerRemaining() });
      const config = expectedConfig(label, wanted);
      const ready = p.waitForResponse(r => {
        if (new URL(r.url()).pathname !== LIST || !['GET', 'POST'].includes(r.request().method())) return false;
        const params = paramsOf(r.request());
        if (typeof params.filters !== 'string') return false;
        const f = (JSON.parse(params.filters) as Filter[]).find(f => f.column_id === label.id);
        return f !== undefined && JSON.stringify(f.filter_config.filter_value) === JSON.stringify(config.filter_value);
      }, { timeout: UI_READY });
      if (config.filter_type === 'number') await p.getByPlaceholder('Value', { exact: true }).fill(String(label.filter[wanted]));
      else if (label.type === 'text') await p.getByPlaceholder('Enter text...', { exact: true }).fill(String(label.filter[wanted]));
      else {
        await p.locator(`[data-filter-value-trigger="${label.id}"]`).click();
        await expect.poll(() => p.locator('[data-filter-value-option][role="radio"]')
          .evaluateAll(nodes => nodes.map(n => n.getAttribute('data-filter-value-option')).sort()), { timeout: UI_READY })
          .toEqual([...label.choices].sort());
        await p.locator(`[data-filter-value-option="${label.filter[wanted]}"][role="radio"]`).click();
        await p.keyboard.press('Escape');
      }
      await p.keyboard.press('Escape');
      await expect(p.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden({ timeout: UI_READY });
      const response = await ready;
      expect(response.status()).toBe(200);
      const params = paramsOf(response.request());
      expect(params.project_id).toBe(projectId);
      const filter = (JSON.parse(String(params.filters)) as Filter[]).find(f => f.column_id === label.id)!;
      expect(filter).toMatchObject({ property_id: `annotation:${label.id}`, filter_config: config });
      const expected = phase === wanted ? [sessionId] : [];
      const [body, replay] = await Promise.all([
        readUIList(response),
        readAPIList(actor.api, params),
      ]);
      expect(body.table.map(r => r.session_id)).toEqual(expected);
      if (expected.length) expect(body.table[0]).toMatchObject({ project_id: projectId, total_traces_count: 2 });
      expect(replay.table.map(r => r.session_id)).toEqual(expected);
      await expect.poll(rowsInGrid, { timeout: UI_READY }).toEqual(expected);
      await testInfo.attach(`filter-${label.id}-${phase}-${wanted}`, { body: JSON.stringify({ params, body, replay }), contentType: 'application/json' });
      if (clearAfter) {
        await p.getByRole('button', { name: 'Filter', exact: true }).click();
        await p.getByRole('button', { name: 'Clear all', exact: true }).click();
        await expect(p.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden({ timeout: UI_READY });
      }
      return params;
    };
    return { page: p, rowsInGrid, readUIList, filterThroughUi };
  };
  const mainUi = makeUi(page);
  // The list request each label's phase-0 UI pass built; replayed through the
  // list API after the correction.
  const uiFilters = new Map<string, Params>();
  // One full UI pass after the correction, on the label whose drawer
  // correction is the most involved. It is the last label, so its filter is
  // the one still applied when check 6 reloads the page.
  const uiAfterCorrection = labels.find(l => l.type === 'categorical' && l.settings.multi_choice)!;
  expect(labels[labels.length - 1]).toBe(uiAfterCorrection);
  const saved: { labelId: string; phase: number; params: Params }[] = [];
  const receipts: unknown[] = [];
  let initial: Score[] = [];
  let current: Score[] = [];
  let previousTimes: { id: string; at: Date }[] = [];
  // By label: every value that was given, in order, and what the last one came back as.
  const given = new Map<string, Value[]>();
  const answers = new Map<string, ScoreApi>();
  try {
    for (const phase of [0, 1] as const) {
      await test.step(`check ${phase ? 5 : 2}: Annotate ${phase ? 'corrects' : 'answers'} all six labels, each saved as it is given`, async () => {
        await page.goto(url, { waitUntil: 'domcontentloaded' });
        await expect.poll(mainUi.rowsInGrid, { timeout: UI_READY }).toEqual(initialGrid);
        await page.locator(`.ag-row[row-id="${sessionId}"] [col-id="session_id"]:visible`).click();
        await expect(drawer).toHaveCount(1, { timeout: UI_READY });
        await expect(drawer.getByRole('tab', { name: 'Conversation', exact: true })).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
        // The button says how many of the answers are one's own.
        const annotate = drawer.getByRole('button', { name: phase ? /^Annotate\s*6$/ : 'Annotate', exact: true });
        await annotate.click();
        const form = drawer.getByTestId('session-annotate-form');
        const kept = form.getByTestId('session-annotate-kept');
        await expect(kept).toHaveText(phase ? '6 of 6 answered, saved' : 'Saved as you answer', { timeout: UI_READY });
        // Each answer is saved by itself, the moment it is given.
        const save = async (label: Label, value: Value, give: () => Promise<void>) => {
          const savedResponse = page.waitForResponse(r => new URL(r.url()).pathname === `${SCORES}bulk/`
            && r.request().method() === 'POST', { timeout: UI_READY });
          await give();
          const response = await savedResponse;
          expect(response.status()).toBe(200);
          const outgoing = response.request().postDataJSON();
          expect(outgoing).toEqual({ source_type: 'trace_session', source_id: sessionId, notes: '',
            scores: [{ label_id: label.id, value, notes: '', score_source: 'human' }] });
          const body = await response.json() as { result: { scores: ScoreApi[]; errors: unknown[] } };
          expect(body.result.errors).toEqual([]);
          expect(body.result.scores.map(s => s.label_id)).toEqual([label.id]);
          given.set(label.id, [...(given.get(label.id) ?? []), value]);
          answers.set(label.id, body.result.scores[0]);
          await testInfo.attach(`answer-${phase}-${label.type}`, { body: JSON.stringify({ outgoing, body }), contentType: 'application/json' });
        };
        for (const label of labels) {
          const card = form.getByRole('group', { name: new RegExp(`^${label.name}, label \\d of 6$`) });
          const wanted = phase ? label.next : label.old;
          if (label.type === 'text' || label.type === 'numeric') {
            // Kept once one leaves the field.
            const field = card.getByRole(label.type === 'text' ? 'textbox' : 'spinbutton', { name: label.name, exact: true });
            await field.fill(String(label.filter[phase]));
            await save(label, wanted, () => field.blur());
          } else if (label.type === 'star') {
            await save(label, wanted, () => card.getByRole('button',
              { name: `${label.filter[phase]} of ${label.settings.no_of_stars}`, exact: true }).click());
          } else if (label.type === 'thumbs_up_down') {
            await save(label, wanted, () => card.getByRole('button', { name: phase ? 'No' : 'Yes', exact: true }).click());
          } else if (!label.settings.multi_choice) {
            const [choice] = (wanted as { selected: string[] }).selected;
            await save(label, wanted, () => card.getByRole('radio', { name: choice, exact: true }).click());
          } else {
            // Choice by choice: first those that come, then those that go.
            let selected = phase ? (label.old as { selected: string[] }).selected : [];
            const { selected: after } = wanted as { selected: string[] };
            const presses = [...after, ...selected.filter(choice => !after.includes(choice))];
            for (const choice of presses) {
              selected = selected.includes(choice) ? selected.filter(one => one !== choice) : [...selected, choice];
              await save(label, { selected }, () => card.getByRole('checkbox', { name: choice, exact: true }).click());
            }
          }
        }
        await expect(kept).toHaveText('6 of 6 answered, saved', { timeout: UI_READY });
        current = await readPG();
        expect(current.map(s => s.label_id)).toEqual(labelIds);
        const items = await probe.pg<{ id: string; queue_id: string; source_type: string; trace_session_id: string;
          trace_id: string | null; observation_span_id: string | null; organization_id: string; workspace_id: string }>(
          `SELECT id, queue_id, source_type, trace_session_id, trace_id, observation_span_id, organization_id, workspace_id
           FROM model_hub_queueitem WHERE queue_id = $1 AND deleted = false`, [queue.id]);
        expect(items).toHaveLength(1);
        expect(items[0]).toMatchObject({ queue_id: queue.id, source_type: 'trace_session', trace_session_id: sessionId,
          trace_id: null, observation_span_id: null, organization_id: actor.organizationId, workspace_id: actor.workspaceId });
        for (const fact of current) {
          const label = labels.find(l => l.id === fact.label_id)!;
          expect(fact).toMatchObject({ source_type: 'trace_session', trace_session_id: sessionId,
            trace_id: null, observation_span_id: null, call_execution_id: null, prototype_run_id: null, dataset_row_id: null,
            tracer_project_id: projectId, organization_id: actor.organizationId, workspace_id: actor.workspaceId,
            annotator_id: actor.userId, queue_item_id: items[0].id, score_source: 'human', deleted: 0, has_delete_timestamp: 0,
            value: phase ? label.next : label.old });
          expect(answers.get(label.id)).toMatchObject({ id: fact.id,
            source_type: 'trace_session', source_id: sessionId, queue_item: items[0].id, queue_id: queue.id, value: fact.value });
          // Every value but the one that stands, in the order they were given.
          expect(fact.value_history.map(h => h.value)).toEqual(given.get(label.id)!.slice(0, -1));
          if (phase) {
            const before = initial.find(s => s.label_id === label.id)!;
            expect(fact.id).toBe(before.id);
            const replaced = fact.value_history[before.value_history.length];
            expect(replaced.value).toEqual(label.old);
            expect(Date.parse(replaced.at)).toBe(previousTimes.find(s => s.id === fact.id)!.at.getTime());
          }
        }
        if (!phase) {
          initial = current;
          previousTimes = await probe.pg<{ id: string; at: Date }>('SELECT id, updated_at AS at FROM model_hub_score WHERE id = ANY($1)', [initial.map(s => s.id)]);
        }
        // The form closes, and what was answered stands beside the words.
        await form.getByRole('button', { name: 'Close annotations', exact: true }).click();
        await expect(form).toHaveCount(0, { timeout: UI_READY });
        const answered = drawer.getByTestId('session-annotations');
        for (const label of labels) {
          const value = phase ? label.next : label.old;
          const display = 'rating' in value ? `${value.rating} of 5`
            : 'selected' in value ? value.selected.join(', ') : 'text' in value ? value.text
              : label.type === 'thumbs_up_down' ? (phase ? 'No' : 'Yes') : String(value.value);
          await expect(answered.getByText(label.name, { exact: true }).locator('..').locator('dd'))
            .toHaveText(display, { timeout: UI_READY });
        }
      });
      await test.step(`check ${phase ? 5 : 3}: one exact latest-score CDC barrier`, async () => {
        await expect.poll(readCH, CDC).toEqual(current);
        expect(await readSource()).toEqual(sourceBefore);
        await testInfo.attach(`score-storage-${phase}`, { body: JSON.stringify({ postgres: current, clickhouse: await readCH() }), contentType: 'application/json' });
      });
      await test.step(`check 4: ${phase ? 'old and corrected' : 'initial'} native catalog/UI/list facts`, async () => {
        // Flatten all 12 independent read-only catalog/value reads into a 4-slot pool.
        const catalogTasks = labels.flatMap(label => [
          async () => {
            const metricsParams = { source: 'traces', category: 'annotation_metric', search: label.name,
              project_ids: projectId, cursor_mode: true, page_size: 25 };
            const metadata = await actor.api.post<MetricsPage>(METRICS, metricsParams);
            expect(metadata.result.metrics.map(m => ({ property_id: m.property_id, output_type: m.output_type })))
              .toEqual([{ property_id: `annotation:${label.id}`, output_type: label.type }]);
            receipts.push({ metricsParams, metadata });
          },
          async () => {
            const valueParams = { source: 'sessions', property_id: `annotation:${label.id}`, project_ids: projectId, page_size: 25 };
            const values = await actor.api.post<ValuePage>(VALUES, valueParams);
            expect(values.result.values.map(v => v.value).sort()).toEqual([...label.choices].sort());
            expect(values.result.has_more).toBe(false);
            receipts.push({ valueParams, values });
          },
        ]);
        await mapLimit(catalogTasks, READ_CONCURRENCY, task => task());
        if (!phase) {
          // Every label type through the real filter UI once: this captures
          // the exact list request the UI builds for that type. Two isolated
          // browser contexts each load Sessions ONCE and clear filters in-place
          // between labels, avoiding 4 redundant SPA reloads.
          const lanes = [
            { ui: makeUi(await lanePage()), labels: labels.slice(0, 3) },
            { ui: mainUi, labels: labels.slice(3) },
          ];
          const settled = await Promise.allSettled(lanes.map(async lane => {
            for (const [idx, label] of lane.labels.entries()) {
              uiFilters.set(label.id, await lane.ui.filterThroughUi(label, 0, 0, { navigate: idx === 0, clearAfter: true }));
            }
          }));
          const rejected = settled.find((s): s is PromiseRejectedResult => s.status === 'rejected');
          if (rejected) throw rejected.reason;
          return;
        }
        // After the correction: the UI-built request for the OLD value (which
        // matched in phase 0) must match nothing, and the same request with
        // only its value changed to the NEW one must match the session. Run the
        // single post-correction UI pass concurrently with bounded API replays
        // (at most 3 concurrent API replays + 1 UI page = 4 in flight).
        const swappedByLabel = new Map<string, Params>();
        const replayJobs: { label: Label; wanted: 0 | 1; params: Params }[] = [];
        for (const label of labels) {
          const captured = uiFilters.get(label.id)!;
          const swapped = swapFilterValue(captured, label);
          expect((JSON.parse(String(swapped.filters)) as Filter[]).find(f => f.column_id === label.id))
            .toMatchObject({ property_id: `annotation:${label.id}`, filter_config: expectedConfig(label, 1) });
          swappedByLabel.set(label.id, swapped);
          replayJobs.push({ label, wanted: 0, params: captured }, { label, wanted: 1, params: swapped });
        }
        let builtAfterCorrection: Params | undefined;
        const settled = await Promise.allSettled([
          (async () => {
            // The UI-built filter after the correction must equal the swapped
            // one the other labels are checked with. Keep clearAfter=false so
            // this filter stays retained when check 6 reloads the Sessions grid.
            const built = await mainUi.filterThroughUi(uiAfterCorrection, 1, 1, { navigate: true, clearAfter: false });
            const own = (q: Params) => (JSON.parse(String(q.filters)) as Filter[]).find(f => f.column_id === uiAfterCorrection.id);
            expect(own(built)).toEqual(own(swappedByLabel.get(uiAfterCorrection.id)!));
            builtAfterCorrection = built;
          })(),
          mapLimit(replayJobs, 3, async ({ label, wanted, params }) => {
            const replay = await readAPIList(actor.api, params);
            expect(replay.table.map(r => r.session_id)).toEqual(wanted ? [sessionId] : []);
            if (wanted) expect(replay.table[0]).toMatchObject({ project_id: projectId, total_traces_count: 2 });
            await testInfo.attach(`filter-${label.id}-1-${wanted}-api`, { body: JSON.stringify({ params, replay }), contentType: 'application/json' });
          }),
        ]);
        const rejected = settled.find((s): s is PromiseRejectedResult => s.status === 'rejected');
        if (rejected) throw rejected.reason;
        // Label order, old then new: the last entry is the retained UI filter.
        for (const label of labels) {
          saved.push(
            { labelId: label.id, phase: 0, params: uiFilters.get(label.id)! },
            { labelId: label.id, phase: 1, params: label === uiAfterCorrection ? builtAfterCorrection! : swappedByLabel.get(label.id)! },
          );
        }
      });
    }
    await test.step('check 7: exact sibling and explicitly scoped tenant negatives with live positive witness', async () => {
      const [ownScores, siblingScores] = await Promise.all([
        actor.api.get<{ result: ScoreApi[] }>(`${SCORES}for-source/`, { source_type: 'trace_session', source_id: sessionId }),
        actor.api.get<{ result: ScoreApi[] }>(`${SCORES}for-source/`, { source_type: 'trace_session', source_id: siblingSessionId }),
      ]);
      expect(ownScores.result.map(s => s.id).sort()).toEqual(initial.map(s => s.id).sort());
      expect(siblingScores.result).toEqual([]);
      const scopesToCheck = [actor, scopes.ownerB, scopes.withWorkspace(actor, scopes.emptyWorkspace.id)];
      const phase1Saved = saved.filter(s => s.phase === 1);
      const negativeTasks = scopesToCheck.flatMap(reader => {
        const sibling = reader === actor;
        return [
          async () => {
            const catalogParams = { source: 'traces', category: 'annotation_metric', search: prefix, cursor_mode: true, page_size: 25,
              ...(sibling ? { project_ids: siblingId } : {}) };
            const catalog = await reader.api.post<MetricsPage>(METRICS, catalogParams);
            expect(catalog.result.metrics).toEqual([]);
            receipts.push({ organizationId: reader.organizationId, workspaceId: reader.workspaceId, catalogParams, catalog });
          },
          ...(!sibling ? [async () => {
            expect((await reader.api.get<{ result: ScoreApi[] }>(`${SCORES}for-source/`,
              { source_type: 'trace_session', source_id: sessionId })).result).toEqual([]);
          }] : []),
          ...phase1Saved.map(entry => async () => {
            const { project_id: _project, ...unscopedParams } = entry.params;
            const params = sibling ? { ...entry.params, project_id: siblingId } : unscopedParams;
            const body = sibling ? await readAPIList(reader.api, params)
              : await reader.api.post<EmptyWorkspacePage>(LIST, params);
            if ('pages' in body) expect(body.table).toEqual([]);
            else {
              expect(body.result.metadata).toEqual({ total_rows: 0 });
              expect(body.result.table).toEqual([]);
            }
            receipts.push({ organizationId: reader.organizationId, workspaceId: reader.workspaceId, params, body });
          }),
        ];
      });
      await mapLimit(negativeTasks, READ_CONCURRENCY, task => task());
      // Explicitly supported scopes only: this does not qualify auth-header fallback or ingestion-key rebinding.
      expect(await readPG()).toEqual(current);
    });
    await test.step('check 6: public soft deletion, old/new exact exclusion and retained UI reload', async () => {
      expect(saved).toHaveLength(12);
      await mapLimit(initial, WRITE_CONCURRENCY, score => actor.api.delete(`${SCORES}${score.id}/`));
      const deleted = await readPG();
      expect(deleted).toEqual(current.map(s => ({ ...s, deleted: 1, has_delete_timestamp: 1 })));
      await expect.poll(readCH, CDC).toEqual(deleted);
      await mapLimit(saved, READ_CONCURRENCY, async entry => {
        const body = await readAPIList(actor.api, entry.params);
        expect(body.table).toEqual([]);
        receipts.push({ deletedFilter: entry, body });
      });
      // ObserveHeader's Reload data refreshes Session-grid without discarding useState extraFilters.
      const retained = saved[saved.length - 1];
      const reload = page.getByRole('button', { name: 'Reload data', exact: true });
      await expect(reload).toBeEnabled({ timeout: UI_READY });
      const refreshed = page.waitForResponse(r => new URL(r.url()).pathname === LIST
        && ['GET', 'POST'].includes(r.request().method())
        && paramsOf(r.request()).filters === retained.params.filters, { timeout: UI_READY });
      await reload.click();
      const response = await refreshed;
      expect(response.status()).toBe(200);
      const body = await mainUi.readUIList(response);
      expect(body.table).toEqual([]);
      await expect.poll(mainUi.rowsInGrid, { timeout: UI_READY }).toEqual([]);
      const [sourceAfter, sessionsAfter, chAfter] = await Promise.all([readSource(), readSessions(), readCH()]);
      expect(sourceAfter).toEqual(sourceBefore);
      expect(sessionsAfter).toEqual(sessions);
      await testInfo.attach('deleted-score-state', { body: JSON.stringify({ postgres: deleted, clickhouse: chAfter, refreshed: body }), contentType: 'application/json' });
    });
  } finally {
    await testInfo.attach('browser-catalog-statuses', { body: JSON.stringify(catalogResponses), contentType: 'application/json' });
    await testInfo.attach('catalog-and-scope-receipts', { body: JSON.stringify(receipts), contentType: 'application/json' });
    await Promise.allSettled([...laneContexts.map(lane => lane.close()), context.close()]);
    await Promise.allSettled(graphReads);
    await testInfo.attach('session-graph-responses', { body: JSON.stringify(graphResponses), contentType: 'application/json' });
  }
});
