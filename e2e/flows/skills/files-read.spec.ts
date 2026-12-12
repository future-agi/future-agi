import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { sendOtlpExport, type OtlpExport, type OtlpKeyValue, type OtlpSpan } from '../../lib/otlp';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { TRACE_LIST_PATH, traceListFilters } from '../../lib/skill-cohort-request';
import { POLL } from '../../lib/state-probe';

// Wire/contracts: fi-collector pkg/adapter (IsFileReadKey, validFileReadValue: integer
// ordinals and counts only) and clickhouse25exporter spanEventsJSON/flattenAttrs; the
// group_by=file read (model_hub/services/skills_hub/runtime_api.py file_groups,
// runtime_files.py version_file_index); the skill.file filter and picker
// (tracer/services/clickhouse/query_builders/filters.py, runtime_reads.file_filter_values);
// FilesReadTable on the skill Runtime tab. sendOtlpExport, not sendTrace: sendTrace
// encodes every number as a double, and the collector keeps file evidence only as ints.
const API = '/model-hub/skills/';
const UI_READY = 45_000;
const ORDINAL = 'fi.skill.files_read.ordinal';
const UNMANAGED = 'fi.skill.files_read.unmanaged_count';
const DROPPED = 'fi.skill.files_read.dropped_count';
const GUIDE = 'references/refund-steps.md';
// A version's files are numbered in code-point order of their paths, never by
// insertion or DB collation: SKILL.md is 0 and the references file is 1 even
// though the references file is published first below.
const ORDER = ['SKILL.md', GUIDE].sort();
const ROOT = '0000000000000001';

type Version = { id: string; number: number; digest: string };
type Published = { result: { skill: { id: string }; version: Version } };
type UsageRow = { version_id: string; traces: number; loads: number; file?: { ordinal: number; path: string } };
type Usage = { result: { rows: UsageRow[]; summary: { traces: number; loads: number; files_read?: Record<string, number> } } };
type Picker = { result: { values: { value: string; label: string; version_id: string }[] } };
type StoredLoad = { trace_id: string; id: string; extra: string; events: string; unmanaged: number; dropped: number; map_keys: string[] };
type Batch = { trace: string; span: string; offset: number; ordinals?: number[]; unmanaged?: number; dropped?: number };

const text = (key: string, value: string): OtlpKeyValue => ({ key, value: { stringValue: value } });
const int = (key: string, value: number): OtlpKeyValue => ({ key, value: { intValue: String(value) } });
const ints = (key: string, values: number[]): OtlpKeyValue =>
  ({ key, value: { arrayValue: { values: values.map(v => ({ intValue: String(v) })) } } });
const texts = (key: string, values: string[]): OtlpKeyValue =>
  ({ key, value: { arrayValue: { values: values.map(v => ({ stringValue: v })) } } });
const wire = (id: string) => id.replaceAll('-', '');

/** The trace ids of the real Observe list response that carries this skill.file filter. */
async function observeFile(page: Page, projectId: string, value: string): Promise<string[]> {
  const filter = [{ column_id: 'skill.file', filter_config: { col_type: 'SKILL', filter_type: 'text', filter_op: 'equals', filter_value: value } }];
  // The predicate never throws: one that throws ends the wait.
  const listed = page.waitForResponse(r => {
    try {
      if (r.request().method() === 'OPTIONS' || !new URL(r.url()).pathname.endsWith(TRACE_LIST_PATH)) return false;
      const items = traceListFilters(r.request().method(), r.url(), () => r.request().postDataJSON()) ?? [];
      return items.some(i => typeof i === 'object' && i !== null && (i as { column_id?: unknown }).column_id === 'skill.file'
        && (i as { filter_config?: { filter_value?: unknown } }).filter_config?.filter_value === value);
    } catch {
      return false;
    }
  }, { timeout: 60_000 });
  listed.catch(() => {});
  await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces&observeLinkFilter=${encodeURIComponent(JSON.stringify(filter))}`);
  const response = await listed;
  expect(response.status()).toBe(200);
  return (await response.json()).result.table.map((row: { trace_id: string }) => row.trace_id);
}

test('SKILLS-E2E-150: name the published files agents read without storing reported file text', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'SKILLS-E2E-150', area: 'skills',
    userGoal: 'See which published files of a skill version agents read, without the product keeping any file text the app reported',
    steps: [
      'publish a skill version with SKILL.md and one references file',
      'send two traced requests whose skill load reports its files in two overlapping batches (integer ordinals and counts, with reported file text beside them; one batch is delivered twice), and a third request that reports only counts',
      'open the skill Runtime tab and read Files read',
      'filter Observe traces by each published file',
    ],
    backendChecks: [
      'every stored span revision, span event and trace row keeps the integer ordinals and counts and a non-reserved control value, and neither ClickHouse, Postgres nor trace detail holds the reported file text',
      'four stored batches make two logical loads in two traces; the count-only request adds no load',
      'usage grouped by file names both files from the stored version with exact load and trace counts and sums the reported counts',
      'the file picker lists both published files and the Observe file filter returns exactly the traces whose load read that file',
    ],
  }),
}, async ({ actor, request, probe, page }, info) => {
  test.setTimeout(300_000);
  page.setDefaultTimeout(UI_READY);
  const name = `files-read-${randomUUID().slice(0, 8)}`;
  const projectName = `${name}-support`;
  // Synthetic text the app reports beside the ordinals, and a control value under
  // a non-reserved key on the same spans; neither is any stored name. The token
  // must reach storage verbatim, so CONTROL can prove the scans below read text.
  const token = redactionSafeSuffix(info.workerIndex);
  const MARKER = `reported_file_text_${token}`;
  const CONTROL = `stored_control_${token}`;
  const published = await actor.api.post<Published>(`${API}publish/`, {
    files: [
      { path: GUIDE, content: '# Refund steps\nConfirm the order before answering.\n' },
      { path: 'SKILL.md', content: `---\nname: ${name}\ndescription: Review the synthetic ${name} fixture.\n---\nRead the refund steps in ${GUIDE}.\n` },
    ],
    labels: ['production'], expected_release_revision: 0, acknowledge_warnings: true,
  });
  const skill = published.result.skill, version = published.result.version;
  const files = await probe.pg<{ path: string; file_count: number }>(
    'SELECT f.path, v.file_count::int AS file_count FROM model_hub_hubskillfile f JOIN model_hub_hubskillversion v ON v.id = f.version_id WHERE v.id = $1 AND v.skill_id = $2',
    [version.id, skill.id]);
  expect(files.map(f => f.path).sort()).toEqual(ORDER);
  expect(files.map(f => f.file_count)).toEqual([2, 2]);

  const traces = { overlap: randomUUID(), repeat: randomUUID(), countOnly: randomUUID() };
  // Each load reports its files in two batches whose ordinals overlap; one
  // logical load per trace and version reads each file once.
  const batches: Batch[] = [
    { trace: traces.overlap, span: '0000000000000002', offset: 100, ordinals: [0, 1], unmanaged: 1 },
    { trace: traces.overlap, span: '0000000000000003', offset: 400, ordinals: [1], dropped: 2 },
    { trace: traces.repeat, span: '0000000000000002', offset: 100, ordinals: [1] },
    { trace: traces.repeat, span: '0000000000000003', offset: 400, ordinals: [1] },
  ];
  // Count-only control: a host that reports reads it cannot name, and no ordinals.
  const control: Batch = { trace: traces.countOnly, span: '0000000000000002', offset: 100, unmanaged: 3, dropped: 1 };
  const base = BigInt(Date.now() - 60_000) * 1_000_000n;
  const at = (ms: number) => String(base + BigInt(ms) * 1_000_000n);
  const identity = [
    text('fi.skill.id', skill.id), text('fi.skill.version_id', version.id), text('fi.skill.name', name),
    int('fi.skill.version', version.number), text('fi.skill.digest', version.digest),
    text('fi.skill.load.evidence', 'agent_read'), text('fi.skill.load.via', 'sdk.read_file'),
    text('gen_ai.agent.name', 'support'), text('e2e.note', CONTROL),
  ];
  const root = (trace: string): OtlpSpan => ({ traceId: wire(trace), spanId: ROOT, name: `${name} request`,
    startTimeUnixNano: at(0), endTimeUnixNano: at(2000), status: { code: 1 }, attributes: [text('e2e.note', CONTROL)] });
  const load = (b: Batch): OtlpSpan => ({ traceId: wire(b.trace), spanId: b.span, parentSpanId: ROOT, name: 'skill.load',
    startTimeUnixNano: at(b.offset), endTimeUnixNano: at(b.offset + 50), status: { code: 1 },
    attributes: [...identity,
      ...(b.ordinals ? [ints(ORDINAL, b.ordinals)] : []),
      ...(b.unmanaged ? [int(UNMANAGED, b.unmanaged)] : []),
      ...(b.dropped ? [int(DROPPED, b.dropped)] : []),
      // The reported file text rides only with the batches, never the count-only control.
      ...(b.ordinals ? [texts('fi.skill.files_read.path', b.ordinals.map(i => `${MARKER}/${ORDER[i]}`)),
        text('fi.skill.files_read.name', MARKER)] : [])],
    ...(b.ordinals ? { events: [{ name: 'skill.file.read', timeUnixNano: at(b.offset + 10),
      attributes: [text('fi.skill.files_read.path', MARKER), text('e2e.note', CONTROL)] }] } : {}),
  });
  const resource = [text('project_name', projectName), text('project_type', 'observe'),
    text('service.name', projectName), text('fi.skill.files_read.path', MARKER)];
  const exportOf = (spans: OtlpSpan[]): OtlpExport => ({ resourceSpans: [{ resource: { attributes: resource },
    scopeSpans: [{ scope: { name: 'e2e-skill-files-read' }, spans }] }] });
  const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey };
  // The second batch of each load arrives in a later export, after its root, with
  // the first batch of the overlap trace delivered again unchanged.
  const first = await sendOtlpExport(request, cfg, exportOf([...Object.values(traces).map(root), load(batches[0]), load(batches[2]), load(control)]));
  const second = await sendOtlpExport(request, cfg, exportOf([load(batches[0]), load(batches[1]), load(batches[3])]));
  await info.attach('files-read-seeded', { contentType: 'application/json', body: JSON.stringify({
    projectName, skillId: skill.id, versionId: version.id, traces, marker: MARKER, control: CONTROL, spans: [...first.spans, ...second.spans] }) });

  const expectedIds = [...Object.values(traces).map(t => `${t}:${ROOT}`), ...[...batches, control].map(b => `${b.trace}:${b.span}`)].sort();
  const live = () => probe.ch<{ project_id: string; trace_id: string; id: string }>(
    'SELECT project_id, trace_id, id FROM spans FINAL WHERE trace_id IN ({a:String}, {b:String}, {c:String})',
    { a: traces.overlap, b: traces.repeat, c: traces.countOnly });
  await expect.poll(async () => (await live()).map(r => `${r.trace_id}:${r.id}`).sort(), POLL.SPAN_VISIBLE).toEqual(expectedIds);
  const projects = await probe.pg<{ id: string }>('SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
    [projectName, actor.organizationId, actor.workspaceId]);
  expect(projects).toHaveLength(1);
  const projectId = projects[0].id;
  expect([...new Set((await live()).map(r => r.project_id))]).toEqual([projectId]);

  await test.step('stored rows keep ordinals and counts, never the reported file text', async () => {
    // The winning revision of each load: only the three integer keys survive in any column.
    const loads = await probe.ch<StoredLoad>(`SELECT trace_id, id, toString(attributes_extra) AS extra, span_events AS events,
        attrs_number['${UNMANAGED}'] AS unmanaged, attrs_number['${DROPPED}'] AS dropped,
        arrayConcat(mapKeys(attrs_string), mapKeys(attrs_number), mapKeys(attrs_bool)) AS map_keys
      FROM spans FINAL WHERE project_id = {p:UUID} AND name = 'skill.load'`, { p: projectId });
    const stored = loads.map(row => {
      const extra = JSON.parse(row.extra || '{}') as Record<string, unknown>;
      return { load: `${row.trace_id}:${row.id}`, ordinals: extra[ORDINAL] ?? null, unmanaged: row.unmanaged, dropped: row.dropped,
        keys: [...row.map_keys, ...Object.keys(extra)].filter(key => key.startsWith('fi.skill.files_read')).sort(),
        events: (JSON.parse(row.events || '[]') as { attributes: unknown }[]).map(event => event.attributes) };
    }).sort((a, b) => a.load.localeCompare(b.load));
    expect(stored).toEqual([...batches, control].map(b => ({ load: `${b.trace}:${b.span}`, ordinals: b.ordinals ?? null,
      unmanaged: b.unmanaged ?? 0, dropped: b.dropped ?? 0,
      keys: [...(b.ordinals ? [ORDINAL] : []), ...(b.unmanaged ? [UNMANAGED] : []), ...(b.dropped ? [DROPPED] : [])].sort(),
      events: b.ordinals ? [{ 'e2e.note': CONTROL }] : [] })).sort((a, b) => a.load.localeCompare(b.load)));
    // Every physical revision and column of every span and trace row in the project.
    const physical = await probe.ch<Record<string, unknown>>('SELECT * FROM spans WHERE project_id = {p:UUID}', { p: projectId });
    expect([...new Set(physical.map(r => `${r.trace_id}:${r.id}`))].sort()).toEqual(expectedIds);
    const spanDump = JSON.stringify(physical);
    expect(spanDump.includes(CONTROL), 'the scan reads stored attribute and event text').toBe(true);
    expect(spanDump.includes(MARKER), 'no stored span row carries reported file text').toBe(false);
    await expect.poll(async () => [...new Set((await probe.ch<{ id: string }>(
      'SELECT toString(id) AS id FROM traces WHERE project_id = {p:UUID}', { p: projectId })).map(r => r.id))].sort(),
    POLL.SPAN_VISIBLE).toEqual(Object.values(traces).sort());
    const traceRows = await probe.ch<Record<string, unknown>>('SELECT * FROM traces WHERE project_id = {p:UUID}', { p: projectId });
    expect(JSON.stringify(traceRows).includes(MARKER), 'no stored trace row carries reported file text').toBe(false);
    // The collector writes ClickHouse only; the Postgres project row and any trace
    // or span row for these traces must not hold the reported text either.
    const pgRows = await probe.pg<{ source: string; row: string }>(`
      SELECT 'project' AS source, to_jsonb(p)::text AS row FROM tracer_project p WHERE p.id = $1
      UNION ALL SELECT 'trace', to_jsonb(t)::text FROM tracer_trace t WHERE t.id = ANY($2::uuid[])
      UNION ALL SELECT 'span', to_jsonb(s)::text FROM tracer_observation_span s WHERE s.trace_id = ANY($2::uuid[])`,
    [projectId, Object.values(traces)]);
    expect(pgRows.filter(r => r.source === 'project').map(r => r.row.includes(projectName))).toEqual([true]);
    expect(pgRows.filter(r => r.row.includes(MARKER)).map(r => r.source), 'no Postgres row carries reported file text').toEqual([]);
    const detail = JSON.stringify((await actor.api.get<{ result: unknown }>(`/tracer/trace/${traces.overlap}/`, { project_id: projectId })).result);
    expect(detail.includes(CONTROL), 'trace detail returns the stored span attributes').toBe(true);
    expect(detail.includes(MARKER), 'trace detail returns no reported file text').toBe(false);
  });

  // A read window must end no later than the server's clock.
  const bounds = () => ({ from: new Date(Date.now() - 3_600_000).toISOString(), to: new Date().toISOString() });
  const usage = (groupBy: string) => actor.api.get<Usage>(`${API}usage/`,
    { ...bounds(), resource_id: skill.id, project_ids: projectId, group_by: groupBy });
  await test.step('one logical load per trace; usage by file names the published files', async () => {
    await expect.poll(async () => (await usage('file')).result.summary.traces, { timeout: 45_000, intervals: [500, 1000, 2000] }).toBe(2);
    const byFile = (await usage('file')).result;
    expect(byFile.rows.map(r => ({ ordinal: r.file?.ordinal, path: r.file?.path, version: r.version_id, loads: r.loads, traces: r.traces }))
      .sort((a, b) => (a.ordinal ?? -1) - (b.ordinal ?? -1))).toEqual([
      // File 0 is read only by the first batch of the overlap trace.
      { ordinal: 0, path: ORDER[0], version: version.id, loads: 1, traces: 1 },
      // File 1 is in all four batches: once per logical load, not once per batch.
      { ordinal: 1, path: ORDER[1], version: version.id, loads: 2, traces: 2 },
    ]);
    expect([byFile.summary.loads, byFile.summary.traces]).toEqual([2, 2]);
    // Counts sum per batch (1 + 3 unmanaged, 2 + 1 dropped), the count-only trace included.
    expect(byFile.summary.files_read).toEqual({ loads_with_evidence: 2, unmanaged_reads: 4, dropped_reads: 3, unmatched_entries: 0, malformed_loads: 0 });
    const byVersion = (await usage('version')).result;
    expect(byVersion.rows.map(r => [r.version_id, r.loads, r.traces])).toEqual([[version.id, 2, 2]]);
    expect([byVersion.summary.loads, byVersion.summary.traces]).toEqual([2, 2]);
    const picker = await actor.api.get<Picker>(`${API}filter-values/`,
      { ...bounds(), project_id: projectId, field: 'skill.file', skill_id: skill.id });
    expect(picker.result.values.map(v => [v.value, v.label, v.version_id])).toEqual(ORDER.map((path, i) => [`${version.id}:${i}`, path, version.id]));
    for (const body of [byFile, byVersion, picker]) expect(JSON.stringify(body).includes(MARKER)).toBe(false);
  });

  await page.setViewportSize({ width: 1440, height: 900 });
  await test.step('Runtime shows the published file names', async () => {
    // Runtime fixes its window at mount; every load is already readable above.
    await page.goto(`/dashboard/skills/${skill.id}?tab=runtime`);
    const section = page.locator('[data-section="files-read"]');
    const rows = section.getByRole('table', { name: 'Files read', exact: true }).locator('tr[data-row="file"]');
    await expect(rows).toHaveCount(2, { timeout: UI_READY });
    await expect(section.getByText(`Files of v${version.number} read by agents, by published file name.`, { exact: true })).toBeVisible();
    for (const [path, loads] of [[ORDER[0], '1'], [ORDER[1], '2']]) {
      await expect(rows.filter({ has: page.getByText(path, { exact: true }) }).getByRole('cell').nth(1)).toHaveText(loads);
    }
    await expect(section.locator('[data-line="files-read-note"]')).toHaveText([
      '4 reads of unmanaged files (outside the published version)', '3 reads counted but not listed by the app']);
    await expect(page.locator('[data-tab="runtime"]')).not.toContainText(MARKER);
    await info.attach('skill-runtime--files-read', { body: await page.screenshot(), contentType: 'image/png' });
  });

  const cases: [number, string[]][] = [[0, [traces.overlap]], [1, [traces.overlap, traces.repeat]]];
  for (const [ordinal, expected] of cases) {
    await test.step(`Observe filtered by ${ORDER[ordinal]} lists exactly its traces`, async () => {
      const listed = await observeFile(page, projectId, `${version.id}:${ordinal}`);
      expect([...listed].sort()).toEqual([...expected].sort());
      for (const id of expected) await expect(page.locator(`.ag-row[row-id="${id}"]:visible`).first()).toBeVisible({ timeout: UI_READY });
      for (const id of Object.values(traces).filter(t => !expected.includes(t))) {
        await expect(page.locator(`.ag-row[row-id="${id}"]:visible`)).toHaveCount(0);
      }
      await info.attach(`observe--file-${ordinal}`, { body: await page.screenshot(), contentType: 'image/png' });
    });
  }
});
