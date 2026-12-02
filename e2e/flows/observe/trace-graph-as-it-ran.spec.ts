import { randomBytes } from 'node:crypto';
import { request as pwRequest } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { browserErrors, shot } from './native-source';

// One browser action chain's first-paint budget, as in the other observe flows
// (native-source.ts UI_READY, trace-ingestion.spec.ts).
const UI_READY = 60_000;

// The trace drawer's detail request (TraceDetailDrawerV2 → GET /tracer/trace/<id>/),
// pinned as OBS-E2E-057 pins it. Its observation_spans tree is what the Agent Graph
// is built from (futureagi/tracer/services/clickhouse/v2/query_builders/trace_detail.py).
const detailPath = (traceId: string) => `/tracer/trace/${traceId}/`;

// The topology node key for spans without graph.node.* attributes:
// frontend/src/components/traceDetail/buildTraceGraph.js spanGroupKey = `${type}:${name}`.
// buildObservedOrderEdges uses the same key, and ObservedOrderEdge.tsx writes it into
// data-source / data-target.
const nodeKey = (type: string, name: string) => `${type}:${name}`;

// Topology edges for the seeded tree (buildTraceGraph inferred strategy + addSentinels):
// 5 parent→child edges (root→agent, agent→A, agent→B, agent→X, agent→Y; A and B each
// aggregate their two spans into one edge), 1 Start→root and 4 leaf→End (A, B, X, Y).
const TOPOLOGY_EDGES = 10;
// Observed-order edges for the seeded timings (see the timeline below):
// A→B ×2 (A1→B1, A2→B2), B→A ×1 (B1→A2), B→X ×1 (B2 ends before X starts).
// X and Y overlap, so the rule gives no X→Y edge.
const OBSERVED_EDGES = 3;

const MS = 1_000_000n; // nanoseconds per millisecond

const hexSpanId = () => randomBytes(8).toString('hex');

interface DetailSpan {
  id: string;
  parent_span_id: string | null;
  name: string;
  observation_type: string;
  start_time: string | null;
  end_time: string | null;
}
interface DetailEntry {
  observation_span: DetailSpan;
  children: DetailEntry[];
}
interface TraceDetail {
  result: { observation_spans: DetailEntry[] };
}
interface StoredSpan {
  id: string;
  parent_span_id: string;
  name: string;
  observation_type: string;
  start_us: string;
  end_us: string;
}
type ProjectRow = { id: string };

const walk = (entries: DetailEntry[]): DetailEntry[] => entries.flatMap((e) => [e, ...walk(e.children)]);

// The serializer emits ISO-like timestamps. This mirrors buildTraceGraph.js toEpochMicros:
// fraction digits past 6 truncated, a missing zone read as UTC. Assertions below use only
// differences between instants, so the zone convention cannot make them pass or fail.
const TIMESTAMP = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$/i;
function epochMicros(value: string | null): number {
  const match = typeof value === 'string' ? TIMESTAMP.exec(value.trim()) : null;
  if (!match) throw new Error(`trace detail timestamp is not ISO-like: ${String(value)}`);
  const [, date, time, fraction, zone] = match;
  let suffix = 'Z';
  if (zone && zone.toUpperCase() !== 'Z') {
    const digits = zone.slice(1).replace(':', '');
    suffix = `${zone[0]}${digits.slice(0, 2)}:${digits.length > 2 ? digits.slice(2, 4) : '00'}`;
  }
  const ms = Date.parse(`${date}T${time}${suffix}`);
  if (!Number.isFinite(ms)) throw new Error(`trace detail timestamp does not parse: ${value}`);
  return ms * 1000 + (fraction ? Number(fraction.slice(0, 6).padEnd(6, '0')) : 0);
}

test.use({ viewport: { width: 1440, height: 900 } });

test(
  'OBS-E2E-073: a looping agent shows its repeated tool calls as a cycle in the trace graph As it ran view',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-073',
      area: 'observe',
      userGoal: "A developer sees a looping agent's repeated tool calls as a cycle in the trace graph",
      steps: [
        'seed one trace whose agent span has four sequential tool children A, B, A, B with minted tool names, then a pair of overlapping tool children',
        'open the trace from the Observe traces grid into the trace drawer',
        'see the Agent Graph default to Structure: topology edges only, no observed-order edges',
        'switch the Agent Graph to "As it ran"',
        'see the A to B edge labelled ×2, an observed B to A edge, and no observed edge between the overlapping pair',
        'switch back to Structure and see the observed-order edges gone',
      ],
      backendChecks: [
        'the trace detail API the drawer calls returns the four tool spans under the one agent parent, in start order, each ending at or before the next starts, and the overlapping pair overlapping',
        'ClickHouse spans FINAL hold every seeded span with its seeded observation type, name, parent and microsecond start and end',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Two POLL.SPAN_VISIBLE polls (spans, curated trace: 30s), five UI_READY action
    // steps (300s), 60s for seeding, the PG read and navigation I/O.
    test.setTimeout(2 * 15_000 + 5 * UI_READY + 60_000);
    page.setDefaultTimeout(UI_READY);
    const checkBrowser = browserErrors(page, testInfo);
    const req = await pwRequest.newContext();
    try {
      // Minted per run; every UI and storage assertion anchors on these names.
      const prefix = `e2e-obs73-${testInfo.workerIndex}-${Date.now().toString(36)}`;
      const projectName = prefix;
      const names = {
        root: `${prefix}-run`,
        agent: `${prefix}-agent`,
        toolA: `${prefix}-search-docs`,
        toolB: `${prefix}-read-page`,
        overlapX: `${prefix}-parallel-x`,
        overlapY: `${prefix}-parallel-y`,
      };
      const ids = {
        root: hexSpanId(),
        agent: hexSpanId(),
        a1: hexSpanId(),
        b1: hexSpanId(),
        a2: hexSpanId(),
        b2: hexSpanId(),
        x: hexSpanId(),
        y: hexSpanId(),
      };
      // Whole-millisecond offsets (so microseconds are exact) inside the agent's window:
      //   root, agent [0, 300]
      //   A1 [10, 20]  B1 [30, 40]  A2 [50, 60]  B2 [70, 80]   sequential, gaps between
      //   X [100, 160]  Y [120, 180]                            overlap each other only
      // The base sits a minute in the past so the traces grid's default window holds it.
      const base = BigInt(Date.now() - 60_000) * MS;
      const at = (ms: number) => base + BigInt(ms) * MS;
      const timing: Record<keyof typeof ids, [bigint, bigint]> = {
        root: [at(0), at(300)],
        agent: [at(0), at(300)],
        a1: [at(10), at(20)],
        b1: [at(30), at(40)],
        a2: [at(50), at(60)],
        b2: [at(70), at(80)],
        x: [at(100), at(160)],
        y: [at(120), at(180)],
      };
      const tool = (key: 'a1' | 'b1' | 'a2' | 'b2' | 'x' | 'y', name: string) => ({
        spanId: ids[key],
        parentSpanId: ids.agent,
        name,
        // fi.span.kind only: graph.node.* would switch the graph to its explicit-key strategy.
        attributes: { 'fi.span.kind': 'tool' },
        startTimeUnixNano: timing[key][0],
        endTimeUnixNano: timing[key][1],
      });

      const seeded = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl,
        apiKey: actor.apiKey,
        secretKey: actor.secretKey,
        projectName,
        rootName: names.root,
        rootSpanId: ids.root,
        rootAttributes: { 'fi.span.kind': 'chain' },
        childName: names.agent,
        childSpanId: ids.agent,
        childAttributes: { 'fi.span.kind': 'agent' },
        startTimeUnixNano: timing.root[0],
        endTimeUnixNano: timing.root[1],
        additionalSpans: [
          tool('a1', names.toolA),
          tool('b1', names.toolB),
          tool('a2', names.toolA),
          tool('b2', names.toolB),
          tool('x', names.overlapX),
          tool('y', names.overlapY),
        ],
      });
      await testInfo.attach('seeded-trace', {
        body: JSON.stringify({
          ...seeded,
          names,
          spanIds: ids,
          timingNs: Object.fromEntries(
            Object.entries(timing).map(([key, [start, end]]) => [key, [String(start), String(end)]]),
          ),
        }),
        contentType: 'application/json',
      });

      const keys = {
        toolA: nodeKey('tool', names.toolA),
        toolB: nodeKey('tool', names.toolB),
        overlapX: nodeKey('tool', names.overlapX),
        overlapY: nodeKey('tool', names.overlapY),
      };

      const projectId = await test.step('storage: spans FINAL hold the seeded types, names, parents and times', async () => {
        const read = () =>
          probe.ch<StoredSpan>(
            `SELECT id, parent_span_id, name, observation_type,
              toString(toUnixTimestamp64Micro(start_time)) AS start_us,
              toString(toUnixTimestamp64Micro(end_time)) AS end_us
             FROM spans FINAL WHERE trace_id = {t:String} ORDER BY id`,
            { t: seeded.traceId },
          );
        let stored: StoredSpan[] = [];
        await expect
          .poll(async () => {
            stored = await read();
            return stored.map((s) => s.id).sort();
          }, POLL.SPAN_VISIBLE)
          .toEqual([...seeded.spanIds].sort());
        await testInfo.attach('stored-spans', { body: JSON.stringify(stored), contentType: 'application/json' });
        const expected: StoredSpan[] = (
          [
            ['root', '', names.root, 'chain'],
            ['agent', ids.root, names.agent, 'agent'],
            ['a1', ids.agent, names.toolA, 'tool'],
            ['b1', ids.agent, names.toolB, 'tool'],
            ['a2', ids.agent, names.toolA, 'tool'],
            ['b2', ids.agent, names.toolB, 'tool'],
            ['x', ids.agent, names.overlapX, 'tool'],
            ['y', ids.agent, names.overlapY, 'tool'],
          ] as const
        )
          .map(([key, parent, name, type]) => ({
            id: ids[key],
            parent_span_id: parent,
            name,
            observation_type: type,
            start_us: String(timing[key][0] / 1000n),
            end_us: String(timing[key][1] / 1000n),
          }))
          .sort((a, b) => a.id.localeCompare(b.id));
        expect(stored).toEqual(expected);

        // The curated `traces` row (keyed by `id`) is a separate best-effort insert after
        // the span batch (OBS-E2E-001); the traces grid lists from it, so wait for it too.
        await expect
          .poll(async () => {
            const traces = await probe.ch<{ id: string }>('SELECT id FROM traces FINAL WHERE id = {t:UUID}', {
              t: seeded.traceId,
            });
            return traces.length;
          }, POLL.SPAN_VISIBLE)
          .toBe(1);

        const projects = await probe.pg<ProjectRow>(
          'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
          [projectName, actor.organizationId, actor.workspaceId],
        );
        expect(projects).toHaveLength(1);
        return projects[0].id;
      });

      const traceRow = page.locator(`.clean-data-table:visible .ag-row[row-id="${seeded.traceId}"]`);
      await test.step('UI: the traces grid lists the seeded trace', async () => {
        await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces`, { waitUntil: 'domcontentloaded' });
        await expect(traceRow.locator('[col-id="trace_name"]')).toHaveText(names.root, { timeout: UI_READY });
      }, { timeout: UI_READY });

      const drawer = page
        .locator('.MuiDrawer-paper:visible')
        .filter({ has: page.getByText(seeded.traceId, { exact: true }) });
      // Agent Graph view toggle: TraceLeftPanel.jsx SegmentedTabs aria-label "Agent graph view",
      // tabs "Structure" (default) and "As it ran".
      const viewToggle = drawer.getByRole('tablist', { name: 'Agent graph view', exact: true });
      const structureTab = viewToggle.getByRole('tab', { name: 'Structure', exact: true });
      const asItRanTab = viewToggle.getByRole('tab', { name: 'As it ran', exact: true });
      // @xyflow/react root and edge-wrapper classes (its documented styling classes).
      const canvas = drawer.locator('.react-flow');
      const allEdges = canvas.locator('.react-flow__edge');
      const observedEdges = canvas.getByTestId('observed-order-edge');
      const observedLabels = canvas.getByTestId('observed-order-edge-label');
      const observed = (source: string, target: string) =>
        canvas.locator(`[data-testid="observed-order-edge"][data-source="${source}"][data-target="${target}"]`);

      const detail = await test.step('UI: open the trace drawer from the grid', async () => {
        const pending = page.waitForResponse(
          (r) => new URL(r.url()).pathname === detailPath(seeded.traceId) && r.request().method() === 'GET',
          { timeout: UI_READY },
        );
        await traceRow.locator('[col-id="trace_name"]').click();
        const response = await pending;
        expect(response.status()).toBe(200);
        const body: TraceDetail = await response.json();
        await testInfo.attach('trace-detail', { body: JSON.stringify(body.result), contentType: 'application/json' });
        await expect(drawer.getByText('Agent Graph', { exact: true })).toBeVisible({ timeout: UI_READY });
        return body;
      }, { timeout: UI_READY });

      await test.step('API: the drawer detail returns the A, B, A, B loop under one agent, in order and non-overlapping', async () => {
        const entries = walk(detail.result.observation_spans);
        expect(entries.map((e) => e.observation_span.id).sort()).toEqual([...seeded.spanIds].sort());
        const agentEntries = entries.filter((e) => e.observation_span.id === ids.agent);
        expect(agentEntries).toHaveLength(1);
        const children = agentEntries[0].children.map((e) => e.observation_span);
        expect(children.map((s) => s.id).sort()).toEqual(
          [ids.a1, ids.b1, ids.a2, ids.b2, ids.x, ids.y].sort(),
        );
        expect(children.map((s) => s.parent_span_id)).toEqual(children.map(() => ids.agent));
        expect(children.map((s) => s.observation_type)).toEqual(children.map(() => 'tool'));

        const byId = new Map(children.map((s) => [s.id, s]));
        const span = (id: string) => byId.get(id)!;
        const start = (id: string) => epochMicros(span(id).start_time);
        const end = (id: string) => epochMicros(span(id).end_time);
        const loop = [ids.a1, ids.b1, ids.a2, ids.b2]
          .slice()
          .sort((p, q) => start(p) - start(q) || (p < q ? -1 : p > q ? 1 : 0));
        expect(loop).toEqual([ids.a1, ids.b1, ids.a2, ids.b2]);
        expect(loop.map((id) => span(id).name)).toEqual([names.toolA, names.toolB, names.toolA, names.toolB]);
        for (let i = 0; i < loop.length - 1; i += 1) {
          expect(end(loop[i]), `${loop[i]} ends at or before ${loop[i + 1]} starts`).toBeLessThanOrEqual(
            start(loop[i + 1]),
          );
        }
        // Relative to A1, in microseconds: zone-independent and exact for the seeded offsets.
        const origin = start(ids.a1);
        expect(loop.map((id) => [start(id) - origin, end(id) - origin])).toEqual([
          [0, 10_000],
          [20_000, 30_000],
          [40_000, 50_000],
          [60_000, 70_000],
        ]);
        // B2 ends before X starts (the B→X observed edge rests on this), and X and Y
        // overlap (the absent X→Y edge rests on this).
        expect(end(ids.b2)).toBeLessThanOrEqual(start(ids.x));
        expect(start(ids.x)).toBeLessThan(start(ids.y));
        expect(end(ids.x)).toBeGreaterThan(start(ids.y));
      });

      await test.step('UI: the Agent Graph defaults to Structure with topology edges only', async () => {
        await expect(structureTab).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
        await expect(asItRanTab).toHaveAttribute('aria-selected', 'false', { timeout: UI_READY });
        await expect(canvas).toHaveCount(1, { timeout: UI_READY });
        // The exact topology count first, so the zero below is not read before the canvas draws.
        await expect(allEdges).toHaveCount(TOPOLOGY_EDGES, { timeout: UI_READY });
        await expect(observedEdges).toHaveCount(0, { timeout: UI_READY });
        await expect(observedLabels).toHaveCount(0, { timeout: UI_READY });
        await shot(page, testInfo, 'agent-graph-structure');
      }, { timeout: UI_READY });

      await test.step('UI: As it ran draws A→B ×2, B→A, and nothing between the overlapping pair', async () => {
        await asItRanTab.click();
        await expect(asItRanTab).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
        await expect(allEdges).toHaveCount(TOPOLOGY_EDGES + OBSERVED_EDGES, { timeout: UI_READY });
        await expect(observedEdges).toHaveCount(OBSERVED_EDGES, { timeout: UI_READY });

        const aToB = observed(keys.toolA, keys.toolB);
        await expect(aToB).toHaveCount(1, { timeout: UI_READY });
        await expect(aToB).toHaveAttribute('data-self-loop', 'false', { timeout: UI_READY });
        await expect(
          canvas.locator(
            `[data-testid="observed-order-edge-label"][data-source="${keys.toolA}"][data-target="${keys.toolB}"]`,
          ),
        ).toHaveText('×2', { timeout: UI_READY });
        // Only A→B repeats, so it is the only labelled observed edge.
        await expect(observedLabels).toHaveText(['×2'], { timeout: UI_READY });

        const bToA = observed(keys.toolB, keys.toolA);
        await expect(bToA).toHaveCount(1, { timeout: UI_READY });
        await expect(bToA).toHaveAttribute('data-self-loop', 'false', { timeout: UI_READY });

        // Positive control for the pair: B2 ended before X started, so B→X is drawn,
        // while the X/Y overlap suppresses any edge between them.
        await expect(observed(keys.toolB, keys.overlapX)).toHaveCount(1, { timeout: UI_READY });
        await expect(observed(keys.overlapX, keys.overlapY)).toHaveCount(0, { timeout: UI_READY });
        await expect(observed(keys.overlapY, keys.overlapX)).toHaveCount(0, { timeout: UI_READY });
        await shot(page, testInfo, 'agent-graph-as-it-ran');
      }, { timeout: UI_READY });

      await test.step('UI: switching back to Structure removes the observed edges', async () => {
        await structureTab.click();
        await expect(structureTab).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
        await expect(allEdges).toHaveCount(TOPOLOGY_EDGES, { timeout: UI_READY });
        await expect(observedEdges).toHaveCount(0, { timeout: UI_READY });
        await expect(observedLabels).toHaveCount(0, { timeout: UI_READY });
        await shot(page, testInfo, 'agent-graph-structure-again');
      }, { timeout: UI_READY });
    } finally {
      await req.dispose();
      await checkBrowser();
    }
  },
);
