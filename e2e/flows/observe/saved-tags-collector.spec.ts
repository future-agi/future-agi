import { randomBytes, randomUUID } from 'node:crypto';
import { request, type Page, type Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Span tag write. The span detail pane's mutation, SpanDetailPane.jsx:1206-1209:
//   return axios.post(apiPath("/tracer/observation-span/update-tags/"), {
//     span_id: spanId,
//     tags: newTags,
// (AddTagsPopover.jsx:36-40 sends the same body.) Routed by futureagi/tracer/urls.py:125
// to views/observation_span.py:2245-2297, which accepts a span that exists only in
// TrajectDB (_collector_span_project).
const SPAN_TAGS = '/tracer/observation-span/update-tags/';
// Trace tag write. The trace list's tag popover, AddTagsPopover.jsx:34-35:
//   axios.patch(apiPath("/tracer/trace/{id}/tags/", { id }), { tags: newTags });
// (SpanDetailPane.jsx:1211-1213 sends the same body.) Routed by tracer/urls.py:124 to
// views/trace.py:2905-2944, body validated by TraceTagsUpdateSerializer (:690-699).
const traceTagsPath = (traceId: string) => `/tracer/trace/${traceId}/tags/`;
// The list request the Observe trace table issues: TraceGrid.jsx:113-119
// (loadTraceObservePage -> endpoints.project.getTracesForObserveProject, utils/axios.js:1470-1471).
const TRACE_LIST = '/tracer/trace/list_traces_of_session/';
// The detail read the drawer issues with { project_id }: api/project/trace-detail.js:19-31
// (endpoints.project.getTrace, utils/axios.js:1438).
const traceDetailPath = (traceId: string) => `/tracer/trace/${traceId}/`;
// The tag suggestion read. The tag input asks useDashboardFilterValues for metric 'tag',
// type 'system_metric', source 'traces', the project and the typed text; the hook
// (hooks/useDashboards.js:1033-1050) sends it through readQuery as a JSON POST
// (utils/axios.js:34-50; endpoints.dashboard.filterValues at :2130), adding the
// property_id buildPropertyRegistryId derives (useDashboards.js:935-951) and its default
// page size. Served by views/dashboard.py:3302-3314 (DashboardViewSet, tracer/urls.py:144).
const FILTER_VALUES = '/tracer/dashboard/filter_values/';
const TAG_PROPERTY_ID = 'system_attribute:traces:tag';
// config/runtime_limits.js:317-321: min(50, INTERACTIVE_MAX_PAGE_SIZE), the latter 100 at :195-199.
const FILTER_VALUE_PAGE_SIZE = 50;
// README "Writing a flow": one browser action's first-paint budget in the observe flows.
const UI_READY = 60_000;

const ROOT_SPAN = 'e2e.obs74.root';
const CHILD_SPAN = 'e2e.obs74.llm-call';

// The tag item the UI sends. A new tag is built by TagInput.jsx:41:
//   onAdd({ name, color: selectedColor || hashColor(name) });
// and both mutations send the current list plus it (SpanDetailPane.jsx:1269-1270,
// AddTagsPopover.jsx:89-95), which on an untagged span or trace is [that item].
// normalizeTag (tagUtils.js:41-49) gives a plain string the same hashColor colour.
// TAG_COLORS and hashColor are tagUtils.js:7-25, ported unchanged; the backend accepts
// the same palette (saved_tags_writer.py:64-73).
const TAG_COLORS = ['#7857FC', '#3B82F6', '#06B6D4', '#22C55E', '#F59E0B', '#EF4444', '#EC4899', '#94A3B8'];
function hashColor(name: string): string {
  let hash = 0;
  for (let i = 0; i < name.length; i++) {
    hash = name.charCodeAt(i) + ((hash << 5) - hash);
  }
  return TAG_COLORS[Math.abs(hash) % TAG_COLORS.length];
}
interface TagItem { name: string; color: string }
const uiTag = (name: string): TagItem => ({ name, color: hashColor(name) });

// Storage. spans and curated_traces both hold the dashed UUID string as trace_id.
// _version is the collector's conversion time (fi-collector
// exporter/trajectdbexporter/converter.go), so a re-send of the same span lands
// with a newer one.
const SPANS_SQL = `SELECT id, ifNull(parent_span_id, '') AS parent_span_id, project_id AS pid, toString(_version) AS v
  FROM spans FINAL WHERE trace_id = {t:String} ORDER BY id`;
const TRACES_SQL = 'SELECT trace_id AS id, project_id AS pid FROM curated_traces FINAL WHERE trace_id = {t:UUID}';
// saved_tags (tracer/services/trajectdb/schema/002_core_tables.sql) is written only by the tag endpoints. Its
// tags column is the JSON array normalize_tag_items returned, objects kept as sent
// (saved_tags_writer.py:161-193, tags_to_text :250-253).
const SAVED_TAGS_SQL = `SELECT entity_type, entity_id, tags, is_deleted
  FROM saved_tags FINAL WHERE project_id = {p:UUID} ORDER BY entity_type, entity_id`;
interface SpanRow { id: string; parent_span_id: string; pid: string; v: string }
interface TraceRow { id: string; pid: string }
interface SavedRow { entity_type: string; entity_id: string; tags: string; is_deleted: number }

// Envelopes. Tag writes answer success_response({id, tags}) (observation_span.py:2297,
// trace.py:2944). The list row carries the trace's tags as `tags` (trace.py:6345, picked
// from the saved row by trace_list.py:2422-2431); TagsCell.jsx:19 shows them only as an
// array. The detail overlays saved tags on the trace (trace_detail.py:471-476, :835-841,
// :894) and on each span (:477-482, :569), nesting children under their parent.
// Suggestions are {value, label} names (views/dashboard.py:3942).
interface TagWriteBody { status: boolean; result: { id: string; tags: unknown } }
interface ListBody { result: { table: Array<{ trace_id: string; tags: unknown }> } }
interface DetailEntry { observation_span: { id: string; tags: unknown }; children?: DetailEntry[] }
interface DetailBody { result: { trace: { tags: unknown }; observation_spans: DetailEntry[] } }
interface ValuesBody { result: { values: Array<{ value: string; label: string }> } }

function spanTagsById(entries: DetailEntry[], out: Record<string, unknown> = {}): Record<string, unknown> {
  for (const entry of entries) {
    out[entry.observation_span.id] = entry.observation_span.tags;
    spanTagsById(entry.children ?? [], out);
  }
  return out;
}
const byValue = (a: { value: string }, b: { value: string }) => (a.value < b.value ? -1 : a.value > b.value ? 1 : 0);

// readQuery sends the list parameters as a JSON POST body (list-pagination.spec.ts).
const sentParams = (sent: Request): Record<string, unknown> => sent.postDataJSON();

// Primary and compare grids stay mounted; read the visible one (trace-ingestion.spec.ts).
const TRACE_NAMES = '.clean-data-table:visible .ag-row [col-id="trace_name"]';
// The Tags column, id 'tags' (LLMTracing/defaultColumns.js:26), renders TagsCell
// (Renderers/common.js:60, CustomTraceRenderer.jsx:99-112): one chip name per tag
// (TagsCell.jsx:81-92), or "+ Tag" when it has none.
const TAG_CELLS = '.clean-data-table:visible .ag-row [col-id="tags"]';
// The drawer's tag row for the selected span is InlineTagsRow (SpanDetailPane.jsx:1225-1288,
// rendered at :2237-2243): a Stack of TagChips, each a div whose span is the name
// (TagChip.jsx:98-170), followed by the add Button labelled "tag". The chips are the
// div > span children of that Button's parent.
const spanChips = (page: Page) => page.getByRole('button', { name: 'tag', exact: true })
  .filter({ visible: true }).locator('xpath=../div/span');

// DisplayPanel -> ColumnVisibilityDropdown, driven as eval-count-tiles.spec.ts drives it.
// Tags is the tenth default column and AG Grid mounts only the columns in view, so keep
// just the two this flow reads. The choice is page state only (LLMTracingView.jsx:2212-2238
// does not save it), so it is made again after every page load.
async function showNameAndTags(page: Page) {
  await page.getByRole('button', { name: 'Display', exact: true }).click();
  await page.getByText('View columns', { exact: true }).click();
  const popup = page.locator('.MuiPopover-paper:visible')
    .filter({ has: page.getByPlaceholder('Search', { exact: true }) });
  await expect(popup.getByText('Tags', { exact: true })).toBeVisible({ timeout: UI_READY });
  const all = popup.getByRole('checkbox', { name: 'Toggle Select all', exact: true });
  await all.check();
  await all.uncheck();
  for (const name of ['Trace Name', 'Tags']) {
    await popup.getByText(name, { exact: true }).locator('..').getByRole('checkbox').check();
  }
  await expect(popup.getByRole('checkbox', { checked: true })).toHaveCount(2, { timeout: UI_READY });
  await page.keyboard.press('Escape');
  await page.keyboard.press('Escape');
  await expect(page.getByText('View columns', { exact: true })).toBeHidden({ timeout: UI_READY });
}

// Saved tags are switched on (FI_SAVED_TAGS_ENABLED) only in the distributed E2E stack;
// the Standalone stack keeps the default off, where a collector-only span has no tag edit.
test.skip(process.env.E2E_STACK === 'standalone', 'Saved tags (FI_SAVED_TAGS_ENABLED) are on only in the distributed E2E stack');
test('OBS-E2E-075: tags saved on a collector-only span and trace survive a re-send and show in the list, the detail and the suggestions', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-075', area: 'observe',
    userGoal: 'A developer tags a span and its trace that arrived only through the collector, and finds those tags kept in the trace list, the trace detail and the project\'s tag suggestions, even after the same spans are sent again.',
    steps: [
      'send one trace with a root and a child span through the collector, with minted stable ids and fixed timestamps',
      'tag the root span through the span tag endpoint with the {name, color} item the span detail pane sends',
      'tag the trace through the trace tag endpoint with the {name, color} item the trace list tag popover sends',
      'send the same trace again with the same ids and timestamps, as a later collector batch would',
      "open the project's trace list and show only the Trace Name and Tags columns",
      'open the trace detail drawer on the root span',
      'reload the page with the drawer open',
      'open the trace list again and show only the Trace Name and Tags columns',
      "ask for the project's tag suggestions with the minted prefix, as the tag input does",
    ],
    backendChecks: [
      'the seeded root and child spans are in TrajectDB spans and the curated row in curated_traces, all under the auto-created project; after the re-send both spans carry a newer _version',
      'both tag writes answer 200 for collector-only ids and echo the item sent, and saved_tags FINAL holds exactly the span row and the trace row with is_deleted 0, each storing the one {name, color} object sent',
      'after the re-send, the trace-list endpoint (replaying the UI request) and the trace-detail endpoint return the saved {name, color} tags, not the ingested []: the trace carries the trace tag, the tagged span the span tag and the other span none',
      "the tag suggestion read (POST /tracer/dashboard/filter_values/, metric 'tag', as useDashboardFilterValues sends it) returns exactly the two tag names for the minted prefix",
      "the trace list's Tags cell shows exactly the trace tag name and the drawer's root-span chips exactly the span tag name, and both still do after a reload",
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 3 x POLL.SPAN_VISIBLE (45 s: first arrival, the saved-tags read, the re-send) plus
  // 6 x UI_READY (360 s: list, Tags cell, drawer, reload, list again, Tags cell) is 405 s
  // of ceilings. Each Tags-cell step includes the column chooser that precedes it, so
  // that step chains several actions on one page load under one UI_READY. The two
  // sends, two tag writes and three API-lane reads share the last 15 s of the approved 420 s.
  test.setTimeout(420_000);
  const req = await request.newContext();
  try {
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const prefix = `e2e-obs74-${suffix}`;
    const projectName = prefix;
    // The a/b letters make the sorted suggestion pair span tag first, then trace tag.
    const spanTag = `${prefix}-a-span`;
    const traceTag = `${prefix}-b-trace`;
    const spanItem = uiTag(spanTag);
    const traceItem = uiTag(traceTag);
    const traceId = randomUUID();
    const rootSpanId = randomBytes(8).toString('hex');
    const childSpanId = randomBytes(8).toString('hex');
    const startTimeUnixNano = BigInt(Date.now() - 60_000) * 1_000_000n;
    const endTimeUnixNano = startTimeUnixNano + 50_000_000n;
    const taggedSpanId = rootSpanId;
    const untaggedSpanId = childSpanId;
    const spanIds = [rootSpanId, childSpanId].sort();
    const send = () => sendTrace(req, {
      collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
      projectName, rootName: ROOT_SPAN, childName: CHILD_SPAN,
      traceId, rootSpanId, childSpanId, startTimeUnixNano, endTimeUnixNano,
    });

    const seeded = await send();
    expect(seeded).toEqual({ traceId, spanIds: [rootSpanId, childSpanId], projectName });
    await testInfo.attach('seeded-ids', {
      body: JSON.stringify({ projectName, traceId, rootSpanId, childSpanId,
        startTimeUnixNano: String(startTimeUnixNano), endTimeUnixNano: String(endTimeUnixNano),
        spanTag, traceTag, spanItem, traceItem }, null, 2),
      contentType: 'application/json',
    });

    const { projectId, firstVersions } = await test.step('storage: both spans and the curated trace arrive under the auto-created project', async () => {
      await expect.poll(async () => ({
        spans: (await probe.tdb<SpanRow>(SPANS_SQL, { t: traceId })).map((row) => row.id),
        traces: (await probe.tdb<TraceRow>(TRACES_SQL, { t: traceId })).map((row) => row.id),
      }), POLL.SPAN_VISIBLE).toEqual({ spans: spanIds, traces: [traceId] });

      const projects = await probe.pg<{ id: string }>(
        'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
        [projectName, actor.organizationId]);
      expect(projects).toHaveLength(1);
      const id = projects[0].id;

      const spans = await probe.tdb<SpanRow>(SPANS_SQL, { t: traceId });
      expect(spans.map((row) => ({ id: row.id, parent_span_id: row.parent_span_id, pid: row.pid })))
        .toEqual(spanIds.map((spanId) => ({
          id: spanId, parent_span_id: spanId === rootSpanId ? '' : rootSpanId, pid: id })));
      expect(await probe.tdb<TraceRow>(TRACES_SQL, { t: traceId })).toEqual([{ id: traceId, pid: id }]);
      return { projectId: id, firstVersions: new Map(spans.map((row) => [row.id, BigInt(row.v)])) };
    });
    await testInfo.attach('project', {
      body: JSON.stringify({ projectId }), contentType: 'application/json' });

    await test.step('API + storage: both tag writes succeed and saved_tags keeps the objects sent', async () => {
      const spanWrite = await actor.api.request<TagWriteBody>('post', SPAN_TAGS,
        { data: { span_id: taggedSpanId, tags: [spanItem] } });
      expect(spanWrite).toEqual({ status: 200, body: { status: true, result: { id: taggedSpanId, tags: [spanItem] } } });
      const traceWrite = await actor.api.request<TagWriteBody>('patch', traceTagsPath(traceId),
        { data: { tags: [traceItem] } });
      expect(traceWrite).toEqual({ status: 200, body: { status: true, result: { id: traceId, tags: [traceItem] } } });

      // The insert is synchronous in the request (saved_tags_writer.py:312), so this
      // normally holds on the first read; SPAN_VISIBLE is only its ceiling.
      await expect.poll(async () => (await probe.tdb<SavedRow>(SAVED_TAGS_SQL, { p: projectId }))
        .map((row) => ({ ...row, tags: JSON.parse(row.tags) as unknown })), POLL.SPAN_VISIBLE)
        .toEqual([
          { entity_type: 'span', entity_id: taggedSpanId, tags: [spanItem], is_deleted: 0 },
          { entity_type: 'trace', entity_id: traceId, tags: [traceItem], is_deleted: 0 },
        ]);
    });

    await test.step('storage: the same trace sent again lands with a newer _version', async () => {
      expect(await send()).toEqual(seeded);
      await expect.poll(async () => ({
        advanced: (await probe.tdb<SpanRow>(SPANS_SQL, { t: traceId }))
          .filter((row) => BigInt(row.v) > (firstVersions.get(row.id) ?? BigInt(row.v)))
          .map((row) => row.id),
        traces: (await probe.tdb<TraceRow>(TRACES_SQL, { t: traceId })).map((row) => row.id),
      }), POLL.SPAN_VISIBLE).toEqual({ advanced: spanIds, traces: [traceId] });
    });

    const listUrl = `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`;
    const traceNames = page.locator(TRACE_NAMES);

    const listParams = await test.step('UI: the project trace list shows the trace', async () => {
      const [listed] = await Promise.all([
        page.waitForResponse((r) => new URL(r.url()).pathname === TRACE_LIST
          && r.request().method() === 'POST' && sentParams(r.request()).project_id === projectId,
        { timeout: UI_READY }),
        page.goto(listUrl, { waitUntil: 'domcontentloaded' }),
      ]);
      expect(listed.status()).toBe(200);
      // Kept as evidence of the shape the grid receives; check 3 asserts it below.
      const shown = await listed.json() as ListBody;
      await testInfo.attach('ui-list-tags', {
        body: JSON.stringify(shown.result.table.map((row) => ({ trace_id: row.trace_id, tags: row.tags })), null, 2),
        contentType: 'application/json' });
      await expect(traceNames).toHaveText([ROOT_SPAN], { timeout: UI_READY });
      return sentParams(listed.request());
    }, { timeout: UI_READY });

    await test.step('UI: the Tags cell shows exactly the trace tag', async () => {
      await showNameAndTags(page);
      await expect(page.locator(TAG_CELLS)).toHaveText([traceTag], { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('UI: the drawer shows exactly the span tag on the root span', async () => {
      await traceNames.first().click();
      // The drawer opens on the root span and renders its id (trace-ingestion.spec.ts).
      await expect(page.getByText(rootSpanId, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(spanChips(page)).toHaveText([spanTag], { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('UI: after a reload the drawer reopens with the same span tag', async () => {
      // The open drawer lives in the URL (LLMTracing/states.js:30-67, :91), so a reload
      // reopens it on the root span and reads the detail again.
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.getByText(rootSpanId, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(spanChips(page)).toHaveText([spanTag], { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('UI: the trace list loads again', async () => {
      // listUrl has no drawer parameter, so the list loads with the drawer closed.
      await page.goto(listUrl, { waitUntil: 'domcontentloaded' });
      await expect(traceNames).toHaveText([ROOT_SPAN], { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('UI: after the reload the Tags cell still shows exactly the trace tag', async () => {
      await showNameAndTags(page);
      await expect(page.locator(TAG_CELLS)).toHaveText([traceTag], { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('API: the list and detail endpoints return the saved tags, not the ingested []', async () => {
      const list = await actor.api.post<ListBody>(TRACE_LIST, listParams);
      const detail = await actor.api.get<DetailBody>(traceDetailPath(traceId), { project_id: projectId });
      const listTags = list.result.table.map((row) => ({ trace_id: row.trace_id, tags: row.tags }));
      const detailTags = { trace: detail.result.trace.tags, spans: spanTagsById(detail.result.observation_spans) };
      await testInfo.attach('api-tags', {
        body: JSON.stringify({ listParams, listTags, detailTags }, null, 2), contentType: 'application/json' });
      expect(listTags).toEqual([{ trace_id: traceId, tags: [traceItem] }]);
      expect(detailTags).toEqual({
        trace: [traceItem], spans: { [taggedSpanId]: [spanItem], [untaggedSpanId]: [] } });
    });

    await test.step('API: the tag suggestions for the minted prefix are exactly the two tag names', async () => {
      // A saved tag counts for its span or trace and is offered by name, never as the
      // object (filter_value_reads.py:212-294, :357-366). The search is a case-insensitive
      // substring match (:825-830).
      const suggestions = await actor.api.post<ValuesBody>(FILTER_VALUES, {
        property_id: TAG_PROPERTY_ID, metric_name: 'tag', metric_type: 'system_metric',
        project_ids: projectId, source: 'traces', search: prefix, page_size: FILTER_VALUE_PAGE_SIZE,
      });
      await testInfo.attach('tag-suggestions', {
        body: JSON.stringify(suggestions.result.values, null, 2), contentType: 'application/json' });
      expect([...suggestions.result.values].sort(byValue))
        .toEqual([spanTag, traceTag].map((name) => ({ value: name, label: name })));
    });
  } finally {
    await req.dispose();
  }
});
