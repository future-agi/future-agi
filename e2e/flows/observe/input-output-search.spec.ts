import { request, type Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// The list requests the trace and span tables send (frontend/src/utils/axios.js).
const LIST = {
  traces: '/tracer/trace/list_traces_of_session/',
  spans: '/tracer/observation-span/list_spans_observe/',
} as const;
const UI_READY = 60_000;
const PAGE_SIZE = 25;
// The reserved leaf the toolbar search puts in the graph's filters
// (frontend/src/sections/projects/LLMTracing/inputOutputSearch.js).
const searchLeaf = (value: string) => ({
  column_id: 'input_output', display_name: 'Input or output',
  filter_config: { col_type: 'SYSTEM_METRIC', filter_type: 'text', filter_op: 'contains', filter_value: value },
});
type Filter = ReturnType<typeof searchLeaf>;
const wire = (r: Request): Record<string, unknown> => r.method() === 'POST'
  ? r.postDataJSON() : Object.fromEntries(new URL(r.url()).searchParams);
const searchValues = (r: Request): string[] => {
  const raw = wire(r).filters;
  if (raw === undefined) return [];
  const filters = (typeof raw === 'string' ? JSON.parse(raw) : raw) as Filter[];
  return filters.filter(f => f.column_id === 'input_output').map(f => f.filter_config.filter_value);
};
interface ListRow { trace_id: string; span_id?: string }

test.use({ viewport: { width: 1600, height: 1100 } });
test('OBS-E2E-079: search traces and spans by input or output text from the toolbar', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-079', area: 'observe',
    userGoal: 'A developer finds traces and spans by what went in or came out, without building a filter',
    steps: [
      'seed three traces: text in a root input, text in a child output, text only in a trace name',
      'in the trace and span tables type each marker into the toolbar search, in a different case',
      'clear the search and get every row back',
    ],
    backendChecks: [
      'all six seeded spans with their input/output are in CH spans (FINAL) for the project',
      'the browser list request carries exactly one input_output contains leaf, and none once cleared',
      'the visible rows equal the list API result for the same leaf, and a name-only match never appears',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(600_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-obs79-${suffix}`;
  const common = `CoMmOn-${suffix}`, inputOnly = `InPuT-${suffix}`, outputOnly = `OuTpUt-${suffix}`;
  const matrix = [
    { names: [`A-root-${suffix}`, `A-child-${suffix}`], inputs: [`${common} ${inputOnly}`, 'child A input'], outputs: ['root A output', 'child A output'] },
    { names: [`B-root-${suffix}`, `B-child-${suffix}`], inputs: ['root B input', 'child B input'], outputs: ['root B output', `${common} ${outputOnly}`] },
    { names: [`C-name-${common}`, `C-child-${suffix}`], inputs: ['root C input', 'child C input'], outputs: ['root C output', 'child C output'] },
  ];
  try {
    const seeded: SeededTrace[] = [];
    for (const [i, item] of matrix.entries()) {
      const at = BigInt(Date.now() - 30_000 + i * 1000) * 1_000_000n;
      seeded.push(await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
        rootName: item.names[0], childName: item.names[1], startTimeUnixNano: at, endTimeUnixNano: at + 50_000_000n,
        rootAttributes: { 'input.value': item.inputs[0], 'output.value': item.outputs[0] },
        childAttributes: { 'input.value': item.inputs[1], 'output.value': item.outputs[1] },
      }));
    }
    const projects = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name=$1 AND organization_id=$2',
      [projectName, actor.organizationId]);
    expect(projects).toHaveLength(1);
    const projectId = projects[0].id;
    await expect.poll(async () => {
      const rows = await probe.ch<{ n: string }>(
        'SELECT count() AS n FROM spans FINAL WHERE project_id={p:UUID} AND (input != \'\' OR output != \'\')',
        { p: projectId });
      return Number(rows[0]?.n ?? 0);
    }, POLL.SPAN_VISIBLE).toBe(6);

    for (const mode of ['traces', 'spans'] as const) {
      const url = `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=${mode === 'traces' ? 'trace' : 'spans'}`;
      const textbox = page.getByRole('textbox', { name: 'Search input or output', exact: true });
      const names = page.locator(
        `.clean-data-table:visible .ag-row [col-id="${mode === 'traces' ? 'trace_name' : 'span_name'}"]`);
      const all = mode === 'traces' ? [[0, 0], [1, 0], [2, 0]] : [[0, 0], [0, 1], [1, 0], [1, 1], [2, 0], [2, 1]];
      // A trace matches when any of its spans does; a span only on its own content.
      const commonMatches = mode === 'traces' ? [[0, 0], [1, 0]] : [[0, 0], [1, 1]];
      const outputMatches = mode === 'traces' ? [[1, 0]] : [[1, 1]];
      const check = async (label: string, value: string, matches: number[][], action: () => Promise<unknown>) => {
        await test.step(`${mode}: ${label}`, async () => {
          const listed = page.waitForResponse(r => {
            if (new URL(r.url()).pathname !== LIST[mode] || r.request().method() === 'OPTIONS') return false;
            if (wire(r.request()).project_id !== projectId) return false;
            const values = searchValues(r.request());
            return value ? values.length === 1 && values[0] === value : values.length === 0;
          }, { timeout: UI_READY });
          await action();
          const response = await listed;
          expect(response.status()).toBe(200);
          const expectedNames = matches.map(([i, j]) => matrix[i].names[j]).sort();
          await expect.poll(async () => (await names.allTextContents()).map(s => s.trim()).sort(),
            { timeout: UI_READY }).toEqual(expectedNames);
          // The same leaf through the list API returns the same rows.
          const rows = await probe.apiList<ListRow>(LIST[mode], {
            project_id: projectId, page_number: 0, page_size: PAGE_SIZE,
            filters: JSON.stringify(value ? [searchLeaf(value)] : []),
          });
          const ids = rows.map(r => mode === 'traces' ? r.trace_id : `${r.trace_id}:${r.span_id}`).sort();
          expect(ids).toEqual(matches.map(([i, j]) => mode === 'traces'
            ? seeded[i].traceId : `${seeded[i].traceId}:${seeded[i].spanIds[j]}`).sort());
        }, { timeout: UI_READY * 2 });
      };
      await check('every seeded row', '', all, () => page.goto(url, { waitUntil: 'domcontentloaded' }));
      await check('common text, any case', common.toLowerCase(), commonMatches, () => textbox.fill(common.toLowerCase()));
      await check('root input only', inputOnly.toUpperCase(), [[0, 0]], () => textbox.fill(inputOnly.toUpperCase()));
      await check('child output only', outputOnly.toLowerCase(), outputMatches, () => textbox.fill(outputOnly.toLowerCase()));
      await check('clear', '', all,
        () => page.getByRole('button', { name: 'Clear input or output search', exact: true }).click());
    }
  } finally {
    await req.dispose();
  }
});
