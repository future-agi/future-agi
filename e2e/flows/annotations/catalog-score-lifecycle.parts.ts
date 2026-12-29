import type { APIRequestContext, Browser, Page, TestInfo } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { authInitScript } from '../../lib/auth';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL, type StateProbe } from '../../lib/state-probe';
import type { TestActor } from '../../lib/provisioning';

// model_hub/serializers/scores.py; AnnotationSidebarContent's native save call.
const SCORES = '/model-hub/scores/';
// AnnotationQueueViewSet default/add-label actions and label create serializer.
const QUEUES = '/model-hub/annotation-queues/';
const LABELS = '/model-hub/annotations-labels/';
// TraceGrid/SpanGrid.readQuery and TraceFilterPanel's catalog adapters.
const LISTS = { trace: '/tracer/trace/list_traces_of_session/',
  span: '/tracer/observation-span/list_spans_observe/' };
const METRICS = '/tracer/dashboard/metrics/';
const VALUES = '/tracer/dashboard/filter_values/';
const UI_READY = 60_000;
// Same budget as POLL.CDC_VISIBLE, polled every 1-2s instead of 2-5s: the wait
// ends within ~2s of the mirror catching up rather than up to 5s later.
const CDC_POLL = { timeout: 180_000, intervals: [1000, 2000] };
// Browser pages running the real filter UI at once. Keeping this at 2 stays
// within the 4-browser single-Granian backend ceiling across 2 CI workers.
const UI_PAGES = 2;
// Bound read-only API sweeps at 4 and write/DELETE mutations at 2 so concurrent
// Playwright workers never saturate ClickHouse's 10-slot semaphore or Granian.
const READ_CONCURRENCY = 4;
const WRITE_CONCURRENCY = 2;

type Value = { value: number | string } | { rating: number } | { text: string } | { selected: string[] };
type Label = { id: string; name: string; type: string; settings: Record<string, unknown>;
  old: Value; next: Value; filter: [string | number, string | number]; choices: string[] };
type Score = { id: string; label_id: string; source_type: string; trace_id: string;
  observation_span_id: string | null; tracer_project_id: string; organization_id: string;
  workspace_id: string; annotator_id: string; queue_item_id: string; score_source: string;
  value: Value; value_history: { value: Value; at: string }[]; deleted: number };
type Filter = { column_id: string; property_id?: string; filter_config: {
  col_type: string; filter_type: string; filter_op: string; filter_value: unknown } };
type ListPage = { result: { table: { trace_id: string; span_id?: string }[]; metadata: {
  has_more: boolean; next_cursor: string | null; query_complete: boolean;
  query_status: string; query_error_code: string | null; total_rows_is_lower_bound: boolean;
} } };

// Replaces the label's old filter value with its new one inside a captured
// UI request, keeping each value's wire type. Fails unless exactly one value
// was replaced, so a changed filter shape cannot turn the check into a no-op.
function swapFilterValue(params: Record<string, string>, label: Label) {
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
  const filters: Filter[] = (JSON.parse(params.filters) as Filter[]).map(f => f.column_id !== label.id ? f
    : { ...f, filter_config: { ...f.filter_config, filter_value: swap(f.filter_config.filter_value) } });
  if (replaced !== 1) throw new Error(`expected one filter value ${String(from)} to swap for ${label.name}, `
    + `replaced ${replaced}: ${params.filters}`);
  return { params: { ...params, filters: JSON.stringify(filters) },
    filter: filters.find(f => f.column_id === label.id)! };
}

// Runs fn over items with at most `limit` in flight; fn receives a stable slot
// index so each concurrent task can own one browser page. Stops taking new
// items after the first failure, waits for active slots to settle so cleanup
// never races an in-flight call, and rethrows the first failure.
async function mapSlots<T>(items: T[], limit: number, fn: (item: T, slot: number, index: number) => Promise<void>) {
  let next = 0;
  let failed = false;
  const settled = await Promise.allSettled(
    Array.from({ length: Math.min(limit, items.length) }, async (_, slot) => {
      while (!failed) {
        const index = next++;
        if (index >= items.length) return;
        try {
          await fn(items[index], slot, index);
        } catch (error) {
          failed = true;
          throw error;
        }
      }
    }),
  );
  const rejected = settled.find((s): s is PromiseRejectedResult => s.status === 'rejected');
  if (rejected) throw rejected.reason;
}

export type TargetKind = 'trace' | 'span';

export interface LifecycleDeps {
  browser: Browser;
  page: Page;
  apiRequest: APIRequestContext;
  actor: TestActor;
  probe: StateProbe;
}

export async function runCatalogScoreLifecycle(targetKind: TargetKind, deps: LifecycleDeps, testInfo: TestInfo) {
  const { browser, page, apiRequest, actor, probe } = deps;
  // Approved ANNOT002 780s + a separate 180s CDC barrier for public soft deletion.
  test.setTimeout(960_000);
  page.setDefaultTimeout(UI_READY);
  const prefix = `e2e-annot${targetKind === 'trace' ? 2 : 3}-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const isSpan = targetKind === 'span';
  const listPath = LISTS[targetKind];
  const rowId = isSpan ? 'span_id' : 'trace_id';
  const seeds: Awaited<ReturnType<typeof sendTrace>>[] = [];
  for (const kind of ['annotated', 'unannotated']) seeds.push(await sendTrace(apiRequest, {
    collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
    projectName: prefix, rootName: `${prefix}-${kind}`, childName: `${prefix}-${kind}-child`,
    resourceAttributes: { project_type: 'observe' },
  }));
  const [target, other] = seeds;
  const sourceType = isSpan ? 'observation_span' : 'trace';
  const sourceId = isSpan ? target.spanIds[1] : target.traceId;
  const targetName = `${prefix}-annotated${isSpan ? '-child' : ''}`;
  await testInfo.attach('source-traces', { body: JSON.stringify(seeds), contentType: 'application/json' });
  await expect.poll(() => probe.ch('SELECT id FROM traces FINAL WHERE id IN ({a:UUID}, {b:UUID}) ORDER BY toString(id)',
    { a: target.traceId, b: other.traceId }), POLL.SPAN_VISIBLE)
    .toEqual(seeds.map(s => ({ id: s.traceId })).sort((a, b) => a.id.localeCompare(b.id)));
  const projects = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
    [prefix, actor.organizationId, actor.workspaceId]);
  expect(projects).toHaveLength(1);
  const projectId = projects[0].id;
  const spanParams = { p: projectId, a: target.traceId, b: other.traceId };
  await expect.poll(() => probe.ch('SELECT id FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id IN ({a:String}, {b:String}) ORDER BY id',
    spanParams), POLL.SPAN_VISIBLE).toEqual(seeds.flatMap(s => s.spanIds).sort().map(id => ({ id })));
  const readSource = () => probe.ch('SELECT * FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id IN ({a:String}, {b:String}) ORDER BY id', spanParams);
  const [sourceBefore, users] = await Promise.all([
    readSource(),
    probe.pg<{ id: string }>('SELECT id FROM accounts_user WHERE email = $1', [actor.email]),
  ]);
  await testInfo.attach('source-spans-before', { body: JSON.stringify(sourceBefore), contentType: 'application/json' });
  expect(users).toHaveLength(1);
  const annotatorId = users[0].id;
  const labels: Label[] = [];
  // LabelInput and AnnotationsLabels.validate_settings require these complete
  // native objects. Automatic annotation stays off; no provider is invoked.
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
        settings: { multi_choice: multi, options: options.map(label => ({ label })),
          auto_annotate: false, rule_prompt: '', strategy: null },
        old: { selected: multi ? [options[0], options[2]] : [options[0]] },
        next: { selected: [options[1]] }, filter: [options[0], options[1]] as [string, string], choices: options };
    }),
  ];
  // Independent label creations, bounded to 2 writes and preserving definition order.
  const createdLabels = new Array<Label>(definitions.length);
  await mapSlots(definitions, WRITE_CONCURRENCY, async (definition, _slot, index) => {
    const created = await actor.api.post<{ result: { id: string } }>(LABELS, {
      name: definition.name, type: definition.type, project: projectId,
      settings: definition.settings, allow_notes: false,
    });
    createdLabels[index] = { ...definition, id: created.result.id };
  });
  labels.push(...createdLabels);
  // Default queues resolve trace-first. An explicit span queue pins its child
  // QueueItem, so the native drawer must submit observation_span, not trace.
  // AnnotationQueueSerializer/create return a bare queue, unlike the default action.
  let queue: { id: string; name: string };
  let spanQueueItemId: string | undefined;
  if (isSpan) {
    queue = await actor.api.post(QUEUES, { name: `${prefix}-queue`, label_ids: labels.map(l => l.id) });
    await actor.api.post(`${QUEUES}${queue.id}/update-status/`, { status: 'active' });
    const added = await actor.api.post<{ result: { added: number; duplicates: number; errors: unknown[] } }>(
      `${QUEUES}${queue.id}/items/add-items/`, { project_id: projectId,
        items: [{ source_type: sourceType, source_id: sourceId }] });
    expect(added.result).toMatchObject({ added: 1, duplicates: 0, errors: [] });
    const items = await probe.pg<{ id: string; source_type: string; observation_span_id: string }>(
      'SELECT id, source_type, observation_span_id FROM model_hub_queueitem WHERE queue_id = $1 AND deleted = false', [queue.id]);
    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({ source_type: sourceType, observation_span_id: sourceId });
    spanQueueItemId = items[0].id;
  } else {
    const created = await actor.api.post<{ result: { queue: { id: string; name: string } } }>(
      `${QUEUES}get-or-create-default/`, { project_id: projectId });
    queue = created.result.queue;
    await mapSlots(labels, WRITE_CONCURRENCY, async label => {
      await actor.api.post(`${QUEUES}${queue.id}/add-label/`, { label_id: label.id });
    });
  }
  const queueId = queue.id;
  await testInfo.attach('annotation-identities', { body: JSON.stringify({ projectId, queueId, labels,
    spanQueueItemId, sourceType, sourceId, annotatorId,
    organizationId: actor.organizationId, workspaceId: actor.workspaceId }), contentType: 'application/json' });
  const fields = `id, label_id, source_type, trace_id, tracer_project_id,
    organization_id, workspace_id, annotator_id, queue_item_id, score_source`;
  const readPG = () => probe.pg<Score>(`SELECT ${fields}, observation_span_id, value, value_history, deleted::integer AS deleted
    FROM model_hub_score WHERE label_id = ANY($1) ORDER BY label_id::text`, [labels.map(l => l.id)]);
  const readCH = async () => (await probe.ch<Omit<Score, 'value' | 'value_history'> & { value: string; value_history: string }>(
    // Existing PeerDB-created String mirrors encode absent span IDs as ''. The
    // bootstrap Nullable(String) mirror uses NULL. Neither identifies a span.
    `SELECT ${fields}, nullIf(observation_span_id, '') AS observation_span_id,
       value, value_history, toUInt8(deleted) AS deleted FROM model_hub_score FINAL
     WHERE label_id IN (${labels.map((_, i) => `{label${i}:UUID}`).join(', ')})
       AND _peerdb_is_deleted = 0 ORDER BY toString(label_id)`,
    Object.fromEntries(labels.map((l, i) => [`label${i}`, l.id]))))
    .map(s => ({ ...s, value: JSON.parse(s.value), value_history: JSON.parse(s.value_history) }));
  expect(await readPG()).toEqual([]);
  const url = `/dashboard/observe/${projectId}/llm-tracing?tab=traces&viewMode=%22graph%22${isSpan ? '&selectedTab=spans' : ''}`;
  // Span row IDs are physical tuples; assert unique minted names in the UI and
  // independent span IDs in its captured API. TraceGrid uses plain trace IDs.
  const cellsOf = (on: Page) => on.locator(`.clean-data-table:visible .ag-row [col-id="${isSpan ? 'span_name' : 'trace_name'}"]`);
  const escapeRegex = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const expectRowsInGrid = async (on: Page, expected: string[]) => {
    const rows = on.locator('.clean-data-table:visible .ag-row');
    await expect(rows).toHaveCount(expected.length, { timeout: UI_READY });
    for (const item of expected) {
      if (isSpan) {
        await expect(
          cellsOf(on).filter({ hasText: new RegExp(`^${escapeRegex(item)}$`) }),
        ).toHaveCount(1, { timeout: UI_READY });
      } else {
        await expect(
          on.locator(`.clean-data-table:visible .ag-row[row-id="${item}"]`),
        ).toHaveCount(1, { timeout: UI_READY });
      }
    }
  };
  const cells = cellsOf(page);
  const initialGrid = isSpan ? ['annotated', 'unannotated'].flatMap(kind =>
    [`${prefix}-${kind}`, `${prefix}-${kind}-child`]).sort() : seeds.map(s => s.traceId).sort();
  let initial: Score[] = [];
  const savedFilters: { labelId: string; filter: Filter }[] = [];
  const complete = (body: ListPage) => expect(body.result.metadata).toMatchObject({
    has_more: false, next_cursor: null, query_complete: true, query_status: 'complete',
    query_error_code: null, total_rows_is_lower_bound: false,
  });

  // The filter each label's phase-0 UI pass built, replayed through the
  // list API after the correction.
  const uiFilters = new Map<string, { params: Record<string, string>; filter: Filter }>();
  const uiAfterCorrection = labels.find(l => l.type === 'categorical' && l.settings.multi_choice)!;
  // Applies one annotation filter through the real filter UI on a loaded Observe
  // page, checks the response, the grid and an API replay, and optionally clears
  // the filter in-place so the next label reuses the mounted SPA without a reload.
  const filterThroughUi = async (
    label: Label,
    phase: 0 | 1,
    wanted: 0 | 1,
    targetPage: Page,
    { navigate, clearAfter }: { navigate: boolean; clearAfter: boolean },
  ) => {
    if (navigate) await targetPage.goto(url, { waitUntil: 'domcontentloaded' });
    await targetPage.getByRole('button', { name: 'Filter', exact: true }).click();
    await targetPage.getByRole('button', { name: 'Property', exact: true }).first().click();
    await targetPage.getByPlaceholder('Search properties...').fill(label.name);
    await targetPage.locator(`[data-filter-property-option="${label.id}"][data-filter-property-category="annotation"]`).click();
    const ready = targetPage.waitForResponse(r => {
      if (new URL(r.url()).pathname !== listPath || r.request().method() === 'OPTIONS') return false;
      const params = r.request().method() === 'POST' ? r.request().postDataJSON() : Object.fromEntries(new URL(r.url()).searchParams);
      const filters: Filter[] = JSON.parse(params.filters);
      const value = filters.find(f => f.column_id === label.id)?.filter_config.filter_value;
      return value !== undefined && JSON.stringify(value).includes(String(label.filter[wanted]));
    }, { timeout: UI_READY });
    if (label.type === 'star' || label.type === 'numeric') await targetPage.getByPlaceholder('Value', { exact: true }).fill(String(label.filter[wanted]));
    else if (label.type === 'text') await targetPage.getByPlaceholder('Enter text...', { exact: true }).fill(String(label.filter[wanted]));
    else {
      await targetPage.locator(`[data-filter-value-trigger="${label.id}"]`).click();
      // CATEGORICAL_OPS/THUMBS_OPS default to single-value "is";
      // the displayed thumbs label differs from its stable API value.
      await targetPage.locator(`[data-filter-value-option="${label.filter[wanted]}"][role="radio"]`).click();
      await targetPage.keyboard.press('Escape');
    }
    await targetPage.keyboard.press('Escape');
    await expect(targetPage.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden({ timeout: UI_READY });
    const response = await ready;
    expect(response.status()).toBe(200);
    const body = await response.json() as ListPage;
    const params: Record<string, string> = response.request().method() === 'POST' ? response.request().postDataJSON()
      : Object.fromEntries(new URL(response.url()).searchParams);
    const filters: Filter[] = JSON.parse(params.filters);
    const filter = filters.find(f => f.column_id === label.id)!;
    expect(filter.filter_config.col_type).toBe('ANNOTATION');
    expect(filter.property_id).toBe(`annotation:${label.id}`);
    const expected = phase === wanted ? [sourceId] : [];
    expect(body.result.table.map(r => r[rowId])).toEqual(expected);
    complete(body);
    const [, replay] = await Promise.all([
      expectRowsInGrid(targetPage, phase === wanted ? [isSpan ? targetName : sourceId] : []),
      actor.api.post<ListPage>(listPath, params),
    ]);
    complete(replay);
    expect(replay.result.table.map(r => r[rowId])).toEqual(expected);
    await testInfo.attach(`filter-${label.type}-${label.id}-${phase}-${wanted}`,
      { body: JSON.stringify({ params, body, replay }), contentType: 'application/json' });
    if (clearAfter) {
      await targetPage.getByRole('button', { name: 'Filter', exact: true }).click();
      await targetPage.getByRole('button', { name: 'Clear all', exact: true }).click();
      await expect(targetPage.getByRole('tab', { name: 'Basic', exact: true })).toBeHidden({ timeout: UI_READY });
    }
    return { params, filter };
  };

  for (const phase of [0, 1] as const) {
    await test.step(`UI: ${phase ? 'correct' : 'submit'} all six native controls`, async () => {
      await page.goto(url, { waitUntil: 'domcontentloaded' });
      await expectRowsInGrid(page, initialGrid);
      await cells.getByText(targetName, { exact: true }).click();
      await page.getByRole('button', { name: 'Actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Annotate', exact: true }).click();
      const drawer = page.locator('.MuiDrawer-paper:visible').filter({ has: page.getByText(queue.name, { exact: true }) });
      await expect(drawer).toHaveCount(1, { timeout: UI_READY });
      await drawer.getByPlaceholder(`${prefix}-text-input`).fill(String(labels[2].filter[phase]));
      // LabelInput renders the label text plus its required asterisk in the
      // header; its parent header and parent input box are stable source structure.
      for (const label of labels.filter(l => l.type !== 'text')) {
        const heading = drawer.getByText(`${label.name}*`, { exact: true });
        const control = heading.locator('..').locator('..');
        const value = phase ? label.next : label.old;
        await heading.click();
        if (label.type === 'numeric') await control.getByRole('spinbutton').fill(String(label.filter[phase]));
        // StarInput's rating hints live inside its MUI Stack; the label header
        // separately shows the label's ordinal (also "2" for this fixture).
        else if (label.type === 'star') await control.locator('.MuiStack-root')
          .getByText(String(label.filter[phase]), { exact: true }).click();
        else if (label.type === 'thumbs_up_down') await control.getByText(phase ? 'No' : 'Yes', { exact: true }).click();
        else {
          if (phase && label.settings.multi_choice) for (const old of (label.old as { selected: string[] }).selected)
            await control.getByText(old, { exact: true }).click();
          for (const choice of (value as { selected: string[] }).selected) await control.getByText(choice, { exact: true }).click();
        }
      }
      const saved = page.waitForResponse(r => new URL(r.url()).pathname === `${SCORES}bulk/`
        && r.request().method() === 'POST', { timeout: UI_READY });
      await drawer.getByRole('button', { name: /^(Save|Update)/ }).click();
      const response = await saved;
      expect(response.status()).toBe(200);
      const outgoing = response.request().postDataJSON();
      expect(outgoing).toMatchObject({ source_type: sourceType, source_id: sourceId });
      if (isSpan) expect(outgoing.queue_item_id).toBe(spanQueueItemId);
      expect(outgoing.scores.map((s: { label_id: string; value: Value }) => ({ id: s.label_id, value: s.value }))
        .sort((a: { id: string }, b: { id: string }) => a.id.localeCompare(b.id)))
        .toEqual(labels.map(l => ({ id: l.id, value: phase ? l.next : l.old })).sort((a, b) => a.id.localeCompare(b.id)));
      const body = await response.json();
      expect(body.result.errors).toEqual([]);
      expect(body.result.scores).toHaveLength(labels.length);
      await testInfo.attach(`bulk-${phase}`, { body: JSON.stringify({ outgoing, body }), contentType: 'application/json' });
    });

    const facts = await readPG();
    await test.step(`backend check ${phase ? 4 : 1}: scoped current score and history`, async () => {
      expect(facts).toHaveLength(labels.length);
      for (const fact of facts) {
        const label = labels.find(l => l.id === fact.label_id)!;
        expect(fact).toMatchObject({ source_type: sourceType, trace_id: target.traceId,
          observation_span_id: isSpan ? sourceId : null, tracer_project_id: projectId, organization_id: actor.organizationId,
          workspace_id: actor.workspaceId, annotator_id: annotatorId, score_source: 'human', deleted: 0,
          value: phase ? label.next : label.old });
        expect(fact.queue_item_id).toMatch(/^[0-9a-f-]{36}$/);
        if (isSpan) expect(fact.queue_item_id).toBe(spanQueueItemId);
        expect(fact.value_history.map(h => h.value)).toEqual(phase ? [label.old] : []);
        for (const history of fact.value_history) expect(Number.isFinite(Date.parse(history.at))).toBe(true);
        if (phase) expect(fact.id).toBe(initial.find(s => s.label_id === label.id)!.id);
      }
      if (!phase) initial = facts;
    });
    await test.step(`backend check ${phase ? 4 : 2}: exact latest CDC score`, async () => {
      await expect.poll(readCH, CDC_POLL).toEqual(facts);
      await testInfo.attach(`score-storage-${phase}`, { body: JSON.stringify({ postgres: facts, clickhouse: await readCH() }), contentType: 'application/json' });
    });

    await test.step(`backend check ${phase ? 5 : 3}: current catalog and native filter parity`, async () => {
      // Flatten independent read-only catalog metadata + filter-value lookups into
      // one bounded 4-slot pool so labels do not serialize METRICS before VALUES.
      const catalogTasks = labels.flatMap(label => [
        async () => {
          const metadata = await actor.api.post<{ result: { metrics: { property_id: string; output_type: string }[] } }>(METRICS,
            { source: isSpan ? 'spans' : 'traces', category: 'annotation_metric', search: label.name, project_ids: projectId, cursor_mode: true, page_size: 25 });
          expect(metadata.result.metrics.map(m => m.property_id)).toEqual([`annotation:${label.id}`]);
        },
        async () => {
          const values = await actor.api.post<{ result: { values: { value: string }[] } }>(VALUES,
            { source: 'traces', property_id: `annotation:${label.id}`, project_ids: projectId, page_size: 25 });
          expect(values.result.values.map(v => v.value).sort()).toEqual([...label.choices].sort());
        },
      ]);
      await mapSlots(catalogTasks, READ_CONCURRENCY, task => task());
      if (!phase) {
        // Every label type through the real filter UI once: this captures the
        // exact wire filter the UI builds for that type. Two isolated browser
        // contexts each load Observe ONCE and clear filters in-place between
        // labels, avoiding 4 redundant SPA reloads and keeping localStorage isolated.
        const extraContexts = await Promise.all(Array.from({ length: UI_PAGES - 1 }, async () => {
          const extraContext = await browser.newContext({ baseURL: E2E.appUrl });
          await extraContext.addInitScript(authInitScript, {
            access: actor.tokens.access,
            refresh: actor.tokens.refresh,
            organizationId: actor.organizationId,
            workspaceId: actor.workspaceId,
          });
          return extraContext;
        }));
        try {
          const extraPages = await Promise.all(extraContexts.map(ctx => ctx.newPage()));
          for (const p of extraPages) p.setDefaultTimeout(UI_READY);
          const slots = [page, ...extraPages];
          const loaded = new Set<number>();
          await mapSlots(labels, slots.length, async (label, slot) => {
            const navigate = !loaded.has(slot);
            loaded.add(slot);
            uiFilters.set(label.id, await filterThroughUi(label, 0, 0, slots[slot], { navigate, clearAfter: true }));
          });
        } finally {
          await Promise.allSettled(extraContexts.map(ctx => ctx.close()));
        }
        return;
      }
      // Run the single post-correction UI pass alongside bounded API replays
      // (at most 3 concurrent list replays + 1 UI page = 4 in flight).
      const uiTargetSwapped = swapFilterValue(uiFilters.get(uiAfterCorrection.id)!.params, uiAfterCorrection);
      const replayJobs = labels.flatMap(label => {
        // After the correction: the UI-built filter for the OLD value (which
        // matched in phase 0) must match nothing, and the same filter with
        // only its value changed to the NEW one must match the target. The
        // positive match proves the swapped filter is well formed, so the
        // empty one cannot pass on a malformed body.
        const captured = uiFilters.get(label.id)!;
        const swapped = label.id === uiAfterCorrection.id ? uiTargetSwapped : swapFilterValue(captured.params, label);
        savedFilters.push({ labelId: label.id, filter: swapped.filter });
        return [
          { label, wanted: 0 as const, params: captured.params },
          { label, wanted: 1 as const, params: swapped.params },
        ];
      });
      const phase1Settled = await Promise.allSettled([
        (async () => {
          const ui = await filterThroughUi(uiAfterCorrection, 1, 1, page, { navigate: true, clearAfter: true });
          expect(ui.filter).toEqual(uiTargetSwapped.filter);
        })(),
        mapSlots(replayJobs, 3, async ({ label, wanted, params }) => {
          const replay = await actor.api.post<ListPage>(listPath, params);
          complete(replay);
          expect(replay.result.table.map(r => r[rowId])).toEqual(wanted ? [sourceId] : []);
          await testInfo.attach(`filter-${label.type}-${label.id}-1-${wanted}-api`,
            { body: JSON.stringify({ params, replay }), contentType: 'application/json' });
        }),
      ]);
      const phase1Rejected = phase1Settled.find((s): s is PromiseRejectedResult => s.status === 'rejected');
      if (phase1Rejected) throw phase1Rejected.reason;
    });
  }

  await test.step('backend check 5: public score soft deletion excludes all corrected matches', async () => {
    await mapSlots(initial, WRITE_CONCURRENCY, async score => {
      await actor.api.delete(`${SCORES}${score.id}/`);
    });
    const deleted = await readPG();
    expect(deleted.map(s => ({ id: s.id, deleted: s.deleted })))
      .toEqual(initial.map(s => ({ id: s.id, deleted: 1 })));
    await expect.poll(readCH, CDC_POLL).toEqual(deleted);
    await mapSlots(savedFilters, READ_CONCURRENCY, async ({ filter }) => {
      const result = await actor.api.post<ListPage>(listPath, { project_id: projectId, page_size: 25, cursor_mode: true,
        filters: JSON.stringify([filter]) });
      complete(result);
      expect(result.result.table).toEqual([]);
    });
    // Annotation scores are derived data; source spans/traces must be untouched.
    const [sourceAfter, traceRows] = await Promise.all([
      readSource(),
      probe.ch('SELECT id FROM traces FINAL WHERE id IN ({a:UUID}, {b:UUID}) ORDER BY toString(id)',
        { a: target.traceId, b: other.traceId }),
    ]);
    expect(sourceAfter).toEqual(sourceBefore);
    expect(traceRows).toEqual(seeds.map(s => ({ id: s.traceId })).sort((a, b) => a.id.localeCompare(b.id)));
    await testInfo.attach('deleted-score-state', { body: JSON.stringify(deleted), contentType: 'application/json' });
  });
}
