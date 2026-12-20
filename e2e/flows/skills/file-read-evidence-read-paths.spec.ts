import { randomBytes, randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { createOtlpFixture, sendOtlpExport, type OtlpJsonValue, type OtlpKeyValue, type OtlpSpan } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// Routes the Skills, Observe, Users, Dashboards, Datasets and Tasks screens call
// (model_hub skills urls, tracer/urls.py, tfc/urls.py). Every read is the actor's own request.
const PUBLISH = '/model-hub/skills/publish/';
const USAGE = '/model-hub/skills/usage/';
const TRACE = '/tracer/trace/';
const SPAN = '/tracer/observation-span/';
const LIST = '/tracer/trace/list_traces_of_session/';
const SESSIONS = '/tracer/trace-session/list_sessions/';
const USERS = '/tracer/users/';
const FILTER_VALUES = '/tracer/dashboard/filter_values/';
const METRICS = '/tracer/dashboard/metrics/';
const DASHBOARD_QUERY = '/tracer/dashboard/query/';
const VALUES = '/api/traces/span-attribute-values/';
const DETAIL = '/api/traces/span-attribute-detail/';
const DATASET = '/tracer/dataset/add_to_new_dataset/';
const PREVIEW = '/tracer/eval-task/sampling_preview/';
// tracer/utils/skill_files_read.py RESERVED_KEY_MESSAGE, and the refusal
// list_traces_of_session answers when its filter compiler refuses a key.
const RESERVED = 'Skill file-read evidence keys cannot be requested.';
const FILTER_REFUSED = 'Trace filter configuration is invalid';
// The evidence namespace and its shipping bounds: MAX_ENTRIES and MAX_ORDINAL in
// tracer/utils/skill_files_read.py, enforced before storage by fi-collector adapter.go.
const PREFIX = 'fi.skill.files_read.';
const ORDINAL = `${PREFIX}ordinal`;
const UNMANAGED = `${PREFIX}unmanaged_count`;
const DROPPED = `${PREFIX}dropped_count`;
const MAX_ENTRIES = 32;
const MAX_ORDINAL = 999_999;
// Exactly MAX_ENTRIES ordinals, the last at MAX_ORDINAL: both published files plus 30 that name none.
const ORDINALS = [1, 0, ...Array.from({ length: MAX_ENTRIES - 3 }, (_, i) => i + 2), MAX_ORDINAL];
const OVER_ENTRIES = Array.from({ length: MAX_ENTRIES + 1 }, (_, i) => i);
const OVER_ORDINAL = [0, MAX_ORDINAL + 1];
// Kept siblings: each read must serve these beside the place a marker was removed from.
const KEPT = 'e2e.s156.kept';
const KEPT_COUNT = 'e2e.s156.kept_count';
// Span events keep only the allowlisted scalar attribute keys (profiles.json
// event_attribute_keys), so the event's kept value rides under one of them.
const EVENT_KEPT = 'fi.capture.missing_reason';

type Attrs = Record<string, unknown>;
type SpanView = { id: string; name: string; span_attributes: Attrs; span_events: { name: string; attributes: Attrs }[] };
type SpanNode = { observation_span: SpanView; children: SpanNode[] };
type Stored = { id: string; trace_id: string; project_id: string; name: string; strings: string; numbers: string;
  extra: string; resource: string; events: string; metadata: string };
type Cell = { column: string; value: string | null; row: string };
type FileRow = { file: { ordinal: number; path: string }; loads: number; traces: number; version_id: string };
type Usage = { result: { rows: FileRow[]; summary: { loads: number; traces: number; files_read: Record<string, number> } } };

const skillFiles = (name: string) => [
  { path: 'SKILL.md', content: `---\nname: ${name}\ndescription: Answer refund questions from the synthetic policy.\n---\nRead references/policy.md first.\n` },
  { path: 'references/policy.md', content: 'Synthetic refund policy: refunds within 30 days.\n' },
];
const text = (value: string): OtlpJsonValue => ({ stringValue: value });
const int = (value: number): OtlpJsonValue => ({ intValue: String(value) });
const flag = (value: boolean): OtlpJsonValue => ({ boolValue: value });
const ints = (values: readonly number[]): OtlpJsonValue => ({ arrayValue: { values: values.map(int) } });
const kv = (entries: Record<string, OtlpJsonValue>): OtlpKeyValue[] =>
  Object.entries(entries).map(([key, value]) => ({ key, value }));
const map = (entries: Record<string, OtlpJsonValue>): OtlpJsonValue => ({ kvlistValue: { values: kv(entries) } });
const wireId = (bytes: number) => randomBytes(bytes).toString('hex');
const dashed = (hex: string) => hex.replace(/(.{8})(.{4})(.{4})(.{4})(.{12})/, '$1-$2-$3-$4-$5');
const flatten = (nodes: SpanNode[]): SpanView[] => nodes.flatMap(node => [node.observation_span, ...flatten(node.children)]);
const evidenceKeys = (attrs: Attrs) => Object.keys(attrs)
  .filter(key => key === 'fi.skill.files_read' || key.startsWith(PREFIX)).sort();

test('SKILLS-E2E-156: skill file-read evidence stays out of every span read path', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'SKILLS-E2E-156', area: 'skills',
    userGoal: 'A developer whose skill loads report the files they read sees only the bounded file ordinals and counts wherever Observe, Users, Dashboards, Datasets, Tasks and Skills read those spans back, never text a host attached to the evidence',
    steps: [
      'publish a skill with SKILL.md and references/policy.md through the public Skills API',
      'send two traces through the OTLP collector with the org API key: a skill.load with exactly 32 file ordinals (the last 999999), an unmanaged and a dropped count, a 33-ordinal load, synthetic reported-text markers under evidence keys and inside the fi / fi.skill containers of span, resource and event attributes, a kept event value under the allowlisted fi.capture.missing_reason key, and a count-only control load whose ordinal is one past 999999',
      'as the signed-in user read the traces back: trace detail, span detail, the trace list with custom columns and filters, sessions, users, attribute keys, span attribute values and detail, catalog filter values, a dashboard widget query, an eval sampling preview and a dataset export of the spans',
      'read the file breakdown of the skill on the Skills usage API',
    ],
    backendChecks: [
      'ClickHouse spans hold no marker and no ordinal batch past either bound: the collector drops each marker sent under an evidence key or inside the span event container (span events keep only allowlisted scalar keys; the kept event value is stored under one), and takes each marker sent inside a span or resource fi / fi.skill container out before storage, storing the container with only its kept sibling (the load fi.skill map as a map, the root fi and the resource fi.skill as JSON text)',
      'stored spans keep exactly the 32 ordinals with counts 1 and 0 on the load and counts 2 and 1 on the count-only control',
      'trace detail, span detail, trace list columns, sessions, users and the PostgreSQL dataset export cells serve each container as stored, holding only its kept sibling (the fi.skill map as an object, the fi JSON text as that text), and the span event with only its allowlisted kept value, with the exact ordinals and counts; no marker is in any response or cell (the spans this flow sends hold no evidence once stored, so these reads have nothing to remove; read-side removal is covered by the tracer unit tests)',
      'every value read, column, filter, breakdown, measure and sampling group that names an evidence key or a container is refused with 400 and the reserved-key message (the trace list filter with its filter refusal); the same request on a kept key returns 200',
      'the Skills file breakdown counts each published file once and exactly 3 unmanaged reads, 1 dropped read, 30 unmatched entries and no malformed load',
    ],
  }),
}, async ({ actor, probe, request }, testInfo) => {
  // Budget: every wait, and every read named here, at its full budget; the rest at an allowance.
  //   OTLP delivery, DELIVERY_MS in lib/otlp-delivery.ts: 30 s
  //   SPAN_VISIBLE poll: 15 s
  //   six ASYNC_JOB polls (sessions, users, key catalog, catalog values, dataset cells, file
  //     breakdown; each normally seconds): 6 x 60 = 360 s
  //   trace detail and two span details at TRACE_DETAIL_DEADLINE_MS: 3 x 9.5 = 28.5 s
  //   the one admitted sampling preview at its read budget (preview_guard.py): 30 s
  //   four dashboard queries at DASHBOARD_ACTION_WALL_DEADLINE_MS (30 s default): 4 x 30 = 120 s
  //   four served filter-value and attribute reads (catalog and legacy filter values, span
  //     attribute values, exact attribute detail) at their 30 s walls
  //     (DASHBOARD_FILTER_VALUE_WALL_MS, FILTER_VALUE_READ_TIMEOUT_MS,
  //     EXACT_ATTRIBUTE_DETAIL_QUERY_TIMEOUT_MS): 4 x 30 = 120 s
  //   subtotal 703.5 s; plus an allowance, not a bound, of 2 s for each of the 23 other API
  //   and probe reads (refusals, and reads of five spans; each normally well under a second): 46 s
  //   total 749.5 s; 900 s leaves about 150 s of margin.
  test.setTimeout(900_000);
  const prefix = `s156-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-${prefix}`;
  const skillName = `${prefix}-refund`;
  const userLabel = `${prefix}-user`;
  const mark = (where: string) => `${prefix}-reported-${where}`;
  // Sent under the evidence keys themselves, or inside the event's fi.skill container (span
  // events keep only the allowlisted scalar keys): the collector drops each one with its key.
  const dropped = { spanKey: mark('span-key'), spanMap: mark('span-map'), resourceKey: mark('resource-key'), eventKey: mark('event-key'),
    eventContainer: mark('event-container') };
  // Sent inside the span and resource fi / fi.skill containers: the collector takes each one out
  // before storage and stores the container with only its kept sibling.
  const held = { skill: mark('skill-container'), fi: mark('fi-text'), resource: mark('resource-container') };
  const kept = { text: `${prefix}-kept-text`, skill: `${prefix}-kept-skill`, fi: `${prefix}-kept-fi`,
    resource: `${prefix}-kept-resource`, event: `${prefix}-kept-event` };
  const markers = [...Object.values(dropped), ...Object.values(held)];
  // The root's fi was sent as JSON text: it is stored as the text written again without its skill
  // member, and every read serves that text as stored.
  const storedFi = JSON.stringify({ kept: kept.fi });
  const receipts: { label: string; status: number }[] = [];

  // A served body carries every anchor and no marker; a refusal is the exact typed 400.
  const served = (label: string, status: number, body: unknown, anchors: string[]) => {
    receipts.push({ label, status });
    const wire = JSON.stringify(body);
    expect(status, `${label}: ${wire.slice(0, 400)}`).toBe(200);
    for (const anchor of anchors) expect(wire, `${label} serves ${anchor}`).toContain(anchor);
    for (const marker of markers) expect(wire, `${label} withholds ${marker}`).not.toContain(marker);
  };
  const refused = (label: string, reply: { status: number; body: unknown }, message = RESERVED) => {
    receipts.push({ label, status: reply.status });
    const wire = JSON.stringify(reply.body);
    expect(reply.status, `${label}: ${wire.slice(0, 400)}`).toBe(400);
    expect(wire, label).toContain(message);
    for (const marker of markers) expect(wire, `${label} withholds ${marker}`).not.toContain(marker);
  };

  const skill = await test.step('publish a skill with two files', async () => {
    const files = skillFiles(skillName);
    const reply = await actor.api.request<{ result: { skill: { id: string }; version: { id: string; number: number; digest: string } } }>(
      'post', PUBLISH, { data: { files, labels: ['production'], expected_release_revision: 0, acknowledge_warnings: true },
        headers: { 'Idempotency-Key': randomUUID() } });
    expect([200, 201], `publish: ${JSON.stringify(reply.body).slice(0, 400)}`).toContain(reply.status);
    const { skill: { id }, version } = reply.body.result;
    const stored = await probe.pg<{ path: string }>('SELECT path FROM model_hub_hubskillfile WHERE version_id = $1', [version.id]);
    expect(stored.map(row => row.path).sort()).toEqual(files.map(file => file.path).sort());
    return { id, version };
  });
  // version_file_index: an ordinal indexes the version's paths in code-point order.
  const paths = skillFiles(skillName).map(file => file.path).sort();
  const unmatched = new Set(ORDINALS.filter(ordinal => ordinal >= paths.length)).size;

  const ids = { traceA: wireId(16), traceB: wireId(16), rootA: wireId(8), load: wireId(8), overLimit: wireId(8),
    rootB: wireId(8), control: wireId(8) };
  const spanIds = [ids.rootA, ids.load, ids.overLimit, ids.rootB, ids.control].sort();
  await test.step('send the skill loads through the OTLP collector', async () => {
    const base = BigInt(Date.now() - 60_000) * 1_000_000n;
    const at = (ms: number) => String(base + BigInt(ms) * 1_000_000n);
    // A verified load: the published identity triple (skill, version, digest).
    const identity = { 'fi.skill.id': text(skill.id), 'fi.skill.version_id': text(skill.version.id),
      'fi.skill.name': text(skillName), 'fi.skill.version': int(skill.version.number),
      'fi.skill.digest': text(skill.version.digest), 'fi.skill.load.via': text('sdk.read_file'),
      'fi.skill.load.evidence': text('agent_read'), 'fi.skill.load.root_file': flag(true),
      'fi.skill.load.cached': flag(false), 'gen_ai.agent.name': text('support') };
    const child = (traceId: string, spanId: string, parentSpanId: string, attributes: Record<string, OtlpJsonValue>): OtlpSpan => ({
      traceId, spanId, parentSpanId, name: 'skill.load', kind: 1, startTimeUnixNano: at(5), endTimeUnixNano: at(40),
      attributes: kv({ ...identity, ...attributes }), status: { code: 1 } });
    const rootA: OtlpSpan = { traceId: ids.traceA, spanId: ids.rootA, name: 'support request', kind: 1,
      startTimeUnixNano: at(0), endTimeUnixNano: at(50), status: { code: 1 }, attributes: kv({
        'session.id': text(`${prefix}-session`), 'user.id': text(userLabel), [KEPT]: text(kept.text),
        'fi.skills.version_ids': { arrayValue: { values: [text(skill.version.id)] } },
        fi: text(JSON.stringify({ skill: { files_read: { reported_text: held.fi } }, kept: kept.fi })) }) };
    const load: OtlpSpan = { ...child(ids.traceA, ids.load, ids.rootA, {
      [ORDINAL]: ints(ORDINALS), [UNMANAGED]: int(1), [DROPPED]: int(0),
      [`${PREFIX}reported_text`]: text(dropped.spanKey),
      'fi.skill.files_read': map({ reported_text: text(dropped.spanMap) }),
      'fi.skill': map({ files_read: map({ reported_text: text(held.skill) }), note: text(kept.skill) }),
      [KEPT]: text(kept.text), [KEPT_COUNT]: int(7) }),
    events: [{ name: 'skill.file.read', timeUnixNano: at(10), attributes: kv({
      [`${PREFIX}reported_text`]: text(dropped.eventKey),
      'fi.skill': map({ files_read: map({ reported_text: text(dropped.eventContainer) }), note: text(kept.event) }),
      [KEPT]: text(kept.text), [EVENT_KEPT]: text(kept.event) }) }] };
    const overLimit = child(ids.traceA, ids.overLimit, ids.rootA, { [ORDINAL]: ints(OVER_ENTRIES) });
    const rootB: OtlpSpan = { traceId: ids.traceB, spanId: ids.rootB, name: 'support request', kind: 1,
      startTimeUnixNano: at(0), endTimeUnixNano: at(50), status: { code: 1 }, attributes: [] };
    const control = child(ids.traceB, ids.control, ids.rootB, { [ORDINAL]: ints(OVER_ORDINAL), [UNMANAGED]: int(2), [DROPPED]: int(1) });
    const resource = (extra: Record<string, OtlpJsonValue>) => ({ attributes: kv({ project_name: text(projectName),
      project_type: text('observe'), 'service.name': text('support'), ...extra }) });
    const fixture = createOtlpFixture({ resourceSpans: [
      { resource: resource({ [`${PREFIX}reported_text`]: text(dropped.resourceKey),
        'fi.skill': map({ files_read: map({ reported_text: text(held.resource) }), note: text(kept.resource) }) }),
      scopeSpans: [{ scope: { name: 'e2e-harness' }, spans: [rootA, load, overLimit] }] },
      { resource: resource({}), scopeSpans: [{ scope: { name: 'e2e-harness' }, spans: [rootB, control] }] },
    ] });
    await sendOtlpExport(request, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey }, fixture);
  });

  const projectId = await test.step('state probe: stored spans hold the bounded evidence and the kept siblings, and no marker', async () => {
    const read = () => probe.ch<Stored>(`SELECT id, trace_id, toString(project_id) AS project_id, name,
        toJSONString(attrs_string) AS strings, toJSONString(attrs_number) AS numbers,
        toString(attributes_extra) AS extra, toString(resource_attrs) AS resource,
        span_events AS events, toString(metadata) AS metadata
      FROM spans FINAL WHERE trace_id IN ({a:String}, {b:String}) ORDER BY id`,
    { a: dashed(ids.traceA), b: dashed(ids.traceB) });
    await expect.poll(async () => (await read()).map(row => row.id), POLL.SPAN_VISIBLE).toEqual(spanIds);
    const rows = await read();
    const holding = (value: string) => rows.filter(row => [row.strings, row.numbers, row.extra, row.resource,
      row.events, row.metadata].some(column => column.includes(value))).map(row => row.id).sort();
    for (const marker of markers) expect(holding(marker), `stored ${marker}`).toEqual([]);
    // No marker reaches storage. Each container is stored with only its kept sibling: the load's
    // fi.skill map as a map in attributes_extra, the root's fi as JSON text in attrs_string, and the
    // resource fi.skill map as JSON text on every span of that resource. The span event keeps only
    // its allowlisted scalar key, which holds its kept value.
    expect(holding(kept.skill)).toEqual([ids.load]);
    expect(holding(kept.fi)).toEqual([ids.rootA]);
    expect(holding(kept.resource)).toEqual([ids.rootA, ids.load, ids.overLimit].sort());
    expect(holding(kept.event)).toEqual([ids.load]);
    const spanRow = (id: string) => rows.find(candidate => candidate.id === id)!;
    expect((JSON.parse(spanRow(ids.rootA).strings) as Attrs).fi).toEqual(storedFi);
    expect((JSON.parse(spanRow(ids.load).extra || '{}') as Attrs)['fi.skill']).toEqual({ note: kept.skill });
    const evidence = (id: string) => {
      const row = spanRow(id);
      const extra = JSON.parse(row.extra || '{}') as Attrs, numbers = JSON.parse(row.numbers) as Attrs;
      return [extra[ORDINAL] ?? null, numbers[UNMANAGED] ?? null, numbers[DROPPED] ?? null];
    };
    expect(evidence(ids.load)).toEqual([ORDINALS, 1, 0]);
    expect(evidence(ids.overLimit)).toEqual([null, null, null]);
    expect(evidence(ids.control)).toEqual([null, 2, 1]);
    const projects = await probe.pg<{ id: string }>('SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
      [projectName, actor.organizationId]);
    expect(projects).toHaveLength(1);
    expect([...new Set(rows.map(row => row.project_id))]).toEqual([projects[0].id]);
    return projects[0].id;
  });

  // One verified load: the exact cap of ordinals, both counts, the fi.skill map as stored (its kept
  // note only), and its event with only the allowlisted key.
  const expectLoad = (label: string, span: SpanView) => {
    const attrs = span.span_attributes;
    expect(evidenceKeys(attrs), label).toEqual([DROPPED, ORDINAL, UNMANAGED]);
    expect([attrs[ORDINAL], attrs[UNMANAGED], attrs[DROPPED]], label).toEqual([ORDINALS, 1, 0]);
    expect(attrs['fi.skill'], label).toEqual({ note: kept.skill });
    expect([attrs[KEPT], attrs[KEPT_COUNT]], label).toEqual([kept.text, 7]);
    expect(span.span_events.map(event => [event.name, event.attributes]), label)
      .toEqual([['skill.file.read', { [EVENT_KEPT]: kept.event }]]);
  };

  await test.step('trace detail and span detail', async () => {
    const detail = await actor.api.request<{ result: { observation_spans: SpanNode[] } }>('get',
      `${TRACE}${dashed(ids.traceA)}/`, { params: { project_id: projectId } });
    served('trace detail', detail.status, detail.body, [kept.skill, kept.fi, kept.event]);
    const spans = flatten(detail.body.result.observation_spans);
    expect(spans.map(span => span.id).sort()).toEqual([ids.rootA, ids.load, ids.overLimit].sort());
    const byId = (id: string) => spans.find(span => span.id === id)!;
    expectLoad('trace detail load', byId(ids.load));
    expect(byId(ids.rootA).span_attributes.fi).toEqual(storedFi);
    expect(evidenceKeys(byId(ids.rootA).span_attributes)).toEqual([]);
    expect(evidenceKeys(byId(ids.overLimit).span_attributes)).toEqual([]);
    const span = (id: string) => actor.api.request<{ result: { observation_span: SpanView } }>('get', `${SPAN}${id}/`,
      { params: { project_id: projectId } });
    const loadSpan = await span(ids.load);
    served('span detail load', loadSpan.status, loadSpan.body, [kept.skill, kept.event]);
    expectLoad('span detail load', loadSpan.body.result.observation_span);
    const controlSpan = await span(ids.control);
    served('span detail control', controlSpan.status, controlSpan.body, [skill.version.id]);
    const control = controlSpan.body.result.observation_span.span_attributes;
    expect(evidenceKeys(control)).toEqual([DROPPED, UNMANAGED]);
    expect([control[UNMANAGED], control[DROPPED]]).toEqual([2, 1]);
  });

  const recent = () => ({ column_id: 'created_at', filter_config: { filter_type: 'datetime', filter_op: 'between',
    filter_value: [new Date(Date.now() - 3_600_000).toISOString(), new Date(Date.now() + 3_600_000).toISOString()] } });
  const leaf = (key: string, value: string) => ({ column_id: key, property_id: `custom_attribute:${key}`,
    filter_config: { col_type: 'SPAN_ATTRIBUTE', filter_type: 'text', filter_op: 'in', filter_value: [value],
      attribute_value_types: ['string'] } });

  await test.step('trace list custom columns and filters', async () => {
    type ListBody = { result: { table: Attrs[] } };
    const list = (filters: unknown[], extra: Attrs = {}) => actor.api.request<ListBody>('post', LIST, { data: {
      project_id: projectId, filters: JSON.stringify([recent(), ...filters]), page_number: 0, page_size: 30,
      cursor_mode: true, ...extra } });
    const columns = await list([], { attribute_keys: JSON.stringify(['fi', 'fi.skill', KEPT]) });
    served('trace list columns', columns.status, columns.body, [kept.fi, kept.skill]);
    const table = columns.body.result.table;
    expect(table.map(row => row.trace_id).sort()).toEqual([dashed(ids.traceA), dashed(ids.traceB)].sort());
    const row = table.find(candidate => candidate.trace_id === dashed(ids.traceA))!;
    expect([row.fi, row['fi.skill'], row[KEPT]]).toEqual([storedFi, { note: kept.skill }, kept.text]);
    refused('trace list evidence column', await list([], { attribute_keys: JSON.stringify([UNMANAGED]) }));
    const filtered = await list([{ ...leaf(KEPT, kept.text), display_name: KEPT }]);
    served('trace list kept filter', filtered.status, filtered.body, []);
    expect(filtered.body.result.table.map(candidate => candidate.trace_id)).toEqual([dashed(ids.traceA)]);
    refused('trace list container filter', await list([{ ...leaf('fi.skill', kept.skill), display_name: 'fi.skill' }]),
      FILTER_REFUSED);
  });

  await test.step('sessions list', async () => {
    const sessions = () => actor.api.request<{ result: { table: Attrs[] } }>('get', SESSIONS,
      { params: { project_id: projectId, page_size: 25, page_number: 0 } });
    await expect.poll(async () => {
      const reply = await sessions();
      return reply.status === 200 ? reply.body.result.table.length : reply.status;
    }, POLL.ASYNC_JOB).toBe(1);
    const reply = await sessions();
    served('sessions list', reply.status, reply.body, [kept.fi, kept.text]);
  });

  await test.step('users list', async () => {
    type UserRow = Attrs & { user_id: string };
    const users = (extra: Attrs = {}) => actor.api.request<{ result: { table: UserRow[] } }>('post', USERS, { data: {
      project_id: projectId, page_size: 25, cursor_mode: true, requested_columns: '[]',
      attribute_keys: JSON.stringify(['fi', KEPT]), filters: '[]', ...extra } });
    await expect.poll(async () => {
      const reply = await users();
      return reply.status === 200 ? reply.body.result.table.map(row => row.user_id) : reply.status;
    }, POLL.ASYNC_JOB).toEqual([userLabel]);
    const listed = await users();
    served('users list', listed.status, listed.body, [kept.fi, kept.text]);
    refused('users evidence column', await users({ attribute_keys: JSON.stringify([ORDINAL]) }));
    const filtered = await users({ filters: JSON.stringify([leaf(KEPT, kept.text)]) });
    served('users kept filter', filtered.status, filtered.body, []);
    expect(filtered.body.result.table.map(row => row.user_id)).toEqual([userLabel]);
    refused('users container filter', await users({ filters: JSON.stringify([leaf('fi', kept.fi)]) }));
  });

  await test.step('attribute keys, values, detail and catalog filter values', async () => {
    type MetricPage = { result: { metrics: { property_id: string }[] } };
    type ValuePage = { result: { values: { value: unknown }[] } };
    const metrics = (search: string) => actor.api.request<MetricPage>('post', METRICS, { data: { source: 'traces',
      category: 'custom_attribute', project_ids: projectId, search, cursor_mode: true, page_size: 25 } });
    await expect.poll(async () => {
      const reply = await metrics('e2e.s156');
      return reply.status === 200 ? reply.body.result.metrics.map(metric => metric.property_id).sort() : reply.status;
    }, POLL.ASYNC_JOB).toEqual([`custom_attribute:${KEPT}`, `custom_attribute:${KEPT_COUNT}`]);
    // No key-name listing is asserted: key listings return key names and metadata, never stored
    // values, and lists and searches of key names are unaffected by the reserved-key checks
    // (reserved_value_key, skill_files_read.py), so a listing would pass with those checks removed.
    // The poll above only waits for the catalog; the value reads below carry the assertions.

    const catalog = (key: string) => actor.api.request<ValuePage>('post', FILTER_VALUES, { data: {
      property_id: `custom_attribute:${key}`, source: 'traces', project_ids: projectId, page_size: 25 } });
    await expect.poll(async () => {
      const reply = await catalog(KEPT);
      return reply.status === 200 ? reply.body.result.values.map(value => value.value) : reply.status;
    }, POLL.ASYNC_JOB).toEqual([kept.text]);
    const keptValues = await catalog(KEPT);
    served('catalog filter values', keptValues.status, keptValues.body, [kept.text]);
    refused('catalog filter values of fi', await catalog('fi'));
    refused('catalog filter values of an evidence key', await catalog(ORDINAL));
    const legacy = (key: string) => actor.api.request<ValuePage>('post', FILTER_VALUES, { data: {
      metric_name: key, metric_type: 'custom_attribute', source: 'traces', project_ids: projectId } });
    const legacyValues = await legacy(KEPT);
    served('filter values', legacyValues.status, legacyValues.body, [kept.text]);
    refused('filter values of fi.skill', await legacy('fi.skill'));

    const values = (key: string) => actor.api.request('get', VALUES, { params: { project_id: projectId, key } });
    const keptTop = await values(KEPT);
    served('span attribute values', keptTop.status, keptTop.body, [kept.text]);
    refused('span attribute values of fi.skill', await values('fi.skill'));
    refused('span attribute values of an evidence key', await values(UNMANAGED));
    const detail = (key: string) => actor.api.request('get', DETAIL, { params: { project_id: projectId, key } });
    const keptDetail = await detail(KEPT);
    served('exact attribute detail', keptDetail.status, keptDetail.body, []);
    refused('exact attribute detail of fi', await detail('fi'));
  });

  await test.step('dashboard widget query', async () => {
    const query = (metric: Attrs, breakdowns: Attrs[] = []) => actor.api.request('post', DASHBOARD_QUERY, { data: {
      workflow: 'observability', project_ids: [projectId], time_range: { preset: '7D' }, granularity: 'day',
      metrics: [metric], breakdowns } });
    const traceCount = { id: 'trace_count', name: 'trace_count', type: 'system_metric', source: 'traces', aggregation: 'count' };
    const by = (key: string) => ({ name: key, type: 'custom_attribute', attribute_key: key, source: 'traces',
      attribute_type: 'string' });
    const sum = (key: string) => ({ id: key, name: key, type: 'custom_attribute', attribute_key: key, source: 'traces',
      aggregation: 'sum', attribute_type: 'number' });
    const grouped = await query(traceCount, [by(KEPT)]);
    served('dashboard kept breakdown', grouped.status, grouped.body, []);
    refused('dashboard container breakdown', await query(traceCount, [by('fi.skill')]));
    const summed = await query(sum(KEPT_COUNT));
    served('dashboard kept measure', summed.status, summed.body, []);
    refused('dashboard evidence measure', await query(sum(UNMANAGED)));
  });

  await test.step('eval sampling preview', async () => {
    // Two preview requests in the whole flow, both here, one after the other. The actor is
    // worker-scoped, and preview_guard.py admits one preview in flight and 12 a minute per actor.
    // The fi.skill group is refused by validate_policy (policy.py attribute) before the guard, so
    // only the kept group is admitted and counted: 1 of the 12. The client never replays a POST.
    // A closed window must end in the past; the spans started a minute before sending.
    // Date.now() is the runner's clock: policy.py refuses an end after the server's now, so this assumes the runner is at most 1 s ahead.
    const preview = (key: string) => actor.api.request('post', PREVIEW, { data: { project: projectId, row_type: 'spans',
      evals: [], sampling_policy: { version: 1, sampling_unit: 'span', mode: 'closed', default: { rate: 100 },
        window: { start: new Date(Date.now() - 3_600_000).toISOString(), end: new Date(Date.now() - 1_000).toISOString() },
        group_by: [{ source: 'span', key }] } } });
    const grouped = await preview(KEPT);
    served('sampling preview kept group', grouped.status, grouped.body, []);
    refused('sampling preview container group', await preview('fi.skill'));
  });

  await test.step('dataset export of the spans', async () => {
    const fields = ['id', 'span_attributes', 'span_events', 'resource_attributes', 'attributes_extra', 'attrs_string'];
    const created = await actor.api.request<{ result: { dataset_id: string } }>('post', DATASET, { data: {
      span_ids: [ids.rootA, ids.load], project: projectId, new_dataset_name: `${prefix}-export`,
      mapping_config: fields.map(field => ({ col_name: field, span_field: field, data_type: field === 'id' ? 'text' : 'json' })) } });
    served('dataset export', created.status, created.body, []);
    const cells = () => probe.pg<Cell>(`SELECT col.name AS column, c.value, c.row_id::text AS row
      FROM model_hub_cell c JOIN model_hub_column col ON col.id = c.column_id
      WHERE c.dataset_id = $1 AND NOT c.deleted AND NOT col.deleted`, [created.body.result.dataset_id]);
    await expect.poll(async () => (await cells()).length, POLL.ASYNC_JOB).toBe(2 * fields.length);
    const exported = await cells();
    served('dataset export cells', 200, exported, [kept.skill, kept.fi, kept.event, kept.resource]);
    const cell = (spanId: string, column: string) => {
      const row = exported.find(candidate => candidate.column === 'id' && candidate.value === spanId)!.row;
      return JSON.parse(exported.find(candidate => candidate.row === row && candidate.column === column)!.value!) as Attrs;
    };
    const attrs = cell(ids.load, 'span_attributes');
    expect(evidenceKeys(attrs)).toEqual([DROPPED, ORDINAL, UNMANAGED]);
    expect([attrs[ORDINAL], attrs[UNMANAGED], attrs[DROPPED], attrs['fi.skill']]).toEqual([ORDINALS, 1, 0, { note: kept.skill }]);
    expect(cell(ids.load, 'attributes_extra')['fi.skill']).toEqual({ note: kept.skill });
    expect(cell(ids.rootA, 'attrs_string').fi).toEqual(storedFi);
  });

  await test.step('Skills file breakdown counts', async () => {
    const usage = () => actor.api.request<Usage>('get', USAGE, { params: { resource_id: skill.id, group_by: 'file',
      from: new Date(Date.now() - 3_600_000).toISOString(), to: new Date().toISOString() } });
    await expect.poll(async () => {
      const reply = await usage();
      return reply.status === 200 ? reply.body.result.summary.loads : reply.status;
    }, POLL.ASYNC_JOB).toBe(1);
    const reply = await usage();
    served('skills file breakdown', reply.status, reply.body, [paths[0], paths[1]]);
    const { rows, summary } = reply.body.result;
    expect([...rows].sort((a, b) => a.file.ordinal - b.file.ordinal)
      .map(row => [row.file, row.loads, row.traces, row.version_id]))
      .toEqual(paths.map((path, ordinal) => [{ ordinal, path }, 1, 1, skill.version.id]));
    expect([summary.loads, summary.traces]).toEqual([1, 1]);
    // Unmanaged and dropped add the load's 1 and 0 to the count-only control's 2 and 1;
    // the 33-ordinal load reached storage without evidence, so it adds nothing.
    expect(summary.files_read).toEqual({ loads_with_evidence: 1, unmanaged_reads: 3, dropped_reads: 1,
      unmatched_entries: unmatched, malformed_loads: 0 });
  });

  await testInfo.attach('s156-read-paths', { contentType: 'application/json', body: JSON.stringify({ projectId,
    skill: { id: skill.id, version: skill.version.id }, traces: [dashed(ids.traceA), dashed(ids.traceB)], receipts,
    unreached: ['read_trace_span AI tool: no HTTP or MCP route serves it', 'eval loader: needs a model-backed eval run',
      'replay sessions: Observe replay is limited to existing-customer orgs'] }) });
});
