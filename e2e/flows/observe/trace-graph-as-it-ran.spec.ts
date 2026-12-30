import { randomBytes } from 'node:crypto';
import { request } from '@playwright/test';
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
// is built from (futureagi/tracer/services/trajectdb/query_builders/trace_detail.py).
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
        'TrajectDB spans hold every seeded span with its seeded observation type, name, parent and microsecond start and end',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Two POLL.SPAN_VISIBLE polls (spans, curated trace: 30s), five UI_READY action
    // steps (300s), 60s for seeding, the PG read and navigation I/O.
    test.setTimeout(2 * 15_000 + 5 * UI_READY + 60_000);
    page.setDefaultTimeout(UI_READY);
    const checkBrowser = browserErrors(page, testInfo);
    const req = await request.newContext();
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
          probe.tdb<StoredSpan>(
            `SELECT id, ifNull(parent_span_id, '') AS parent_span_id, name, observation_type,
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

        // The `curated_traces` row (keyed by `trace_id`) is a separate best-effort insert after
        // the span batch (OBS-E2E-001); the traces grid lists from it, so wait for it too.
        await expect
          .poll(async () => {
            const traces = await probe.tdb<{ id: string }>('SELECT trace_id AS id FROM curated_traces FINAL WHERE trace_id = {t:UUID}', {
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

// Observed-order edges for the crossing fixture below: A→D ×2, D→A ×1, D→B ×1, B→C ×2, C→B ×1.
// C0 is still running when A1 starts, so it gives no C→A edge. The nested C under A1 and D under
// B1 are each alone in their sibling group, so they add none.
const CROSSING_OBSERVED_EDGES = 5;

type ScreenRect = { left: number; right: number; top: number; bottom: number };

// The layout pass treats chips that only touch as clear; half a pixel absorbs screen rounding.
const RENDERED_OVERLAP_SLACK = 0.5;
const screenRectsIntersect = (a: ScreenRect, b: ScreenRect) =>
  Math.min(a.right, b.right) - Math.max(a.left, b.left) > RENDERED_OVERLAP_SLACK &&
  Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > RENDERED_OVERLAP_SLACK;

test(
  'OBS-E2E-074: two repeated transitions whose edges cross draw both ×2 chips clear of each other in the trace graph As it ran view',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-074',
      area: 'observe',
      userGoal: 'A developer can read both repeat counts where two repeated transitions cross in the trace graph',
      steps: [
        'seed one trace whose agent span runs tool children C, A, D, A, D, B, C, B, C (the first C still running when the first A starts), with a C nested under the first A and a D nested under the first B, B named short and the others long',
        'open the trace from the Observe traces grid into the trace drawer',
        'switch the Agent Graph to "As it ran"',
        'see the A to D and B to C edges each labelled ×2, where the two chips would overlap at their default spots, with the chips drawn apart once the nodes are measured',
      ],
      backendChecks: [
        'TrajectDB spans hold every seeded span and the curated traces row exists before the grid is opened',
      ],
      browserChecks: [
        'A and B are drawn on one row and C and D on the row below, in the same left-to-right order, so the A to D and B to C edges cross',
        'the B node is drawn narrower than the D node, so the two labelled edges end on nodes of different widths',
        "each chip's default spot, the middle of its edge between the drawn nodes, intersects the other's, so at least one chip had to move",
        'once the chip positions stop changing, both ×2 chips are visible and their rendered rectangles do not intersect',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Two POLL.SPAN_VISIBLE polls (spans, curated trace: 30s), four UI_READY action
    // steps (240s), 60s for seeding, the PG read and navigation I/O.
    test.setTimeout(2 * 15_000 + 4 * UI_READY + 60_000);
    page.setDefaultTimeout(UI_READY);
    const checkBrowser = browserErrors(page, testInfo);
    const req = await request.newContext();
    try {
      const prefix = `e2e-obs74-${testInfo.workerIndex}-${Date.now().toString(36)}`;
      const projectName = prefix;
      // AgentNode caps a name at 100 px and is at least 80 px wide: "fetch" keeps B at about
      // the minimum, while the minted names run past the cap and draw A, C and D wider.
      const names = {
        root: `${prefix}-run`,
        agent: `${prefix}-agent`,
        toolA: `${prefix}-plan-step`,
        toolB: 'fetch',
        toolC: `${prefix}-parse-step`,
        toolD: `${prefix}-write-step`,
      };
      const ids = {
        root: hexSpanId(),
        agent: hexSpanId(),
        c0: hexSpanId(),
        a1: hexSpanId(),
        cInA1: hexSpanId(),
        d1: hexSpanId(),
        a2: hexSpanId(),
        d2: hexSpanId(),
        b1: hexSpanId(),
        dInB1: hexSpanId(),
        c1: hexSpanId(),
        b2: hexSpanId(),
        c2: hexSpanId(),
      };
      // The agent pattern this stands for: a tool-calling agent starts parsing the request (C)
      // and starts planning (A) before that parse returns, runs a plan → write loop twice
      // (A, D), then a fetch → parse loop twice (B, C), and two of its tools call another tool
      // themselves (the planner parses a sub-step, fetch writes what it downloads). One tool is
      // then reached both from the agent and from inside another tool.
      //
      // Whole-millisecond offsets inside the agent's window [0, 300]:
      //   C0 [10, 35]   A1 [30, 40] holding C [32, 38]   D1 [50, 60]   A2 [70, 80]   D2 [90, 100]
      //   B1 [110, 120] holding D [112, 118]   C1 [130, 140]   B2 [150, 160]   C2 [170, 180]
      // The nested spans give the topology edges A→C and B→D, so C and D sit one row below
      // A and B; the agent's children in order give A→D ×2 and B→C ×2, which cross. C0 ends
      // after A1 starts, so the observed order has no C→A edge.
      //
      // Why C0 leads, worked by hand through AgentGraph's dagre layout (@dagrejs/dagre, TB,
      // 140 x 44 boxes, nodesep 60, edgesep 20, ranksep 50, Stop left out, positions are
      // centres). The detail API lists children by start time, so buildTraceGraph adds nodes
      // Start, root, agent, C, A, D, B and edges root→agent, agent→C, agent→A, A→C, agent→D,
      // agent→B, B→D, Start→root. Ranks (dagre doubles minlen): agent 4, A and B 6, C and D 8,
      // so agent→C and agent→D take zero-width dummies c5 c6 c7 and d5 d6 d7, and every
      // one-row edge one dummy (a5, ac7, b5, bd7).
      //  - Order. initOrder walks agent's successors in edge order (c5, a5, d5, b5): rank 8 is
      //    [C, D], rank 7 [c7, ac7, d7, bd7]. The first (upward) sweep ties c7/ac7 (both over C)
      //    and d7/bd7 (over D); either tie rule (dummy creation order, or current order) keeps
      //    c7 then d7 first, since agent→C precedes A→C and agent→D precedes B→D. So rank 6 is
      //    [c6, A, d6, B]: no crossings, kept as best (a later sweep replaces it only with
      //    strictly fewer). Exactly one long-edge dummy lies between A and B, and that is what
      //    the overlap rests on: if dagre kept the last order on equal crossings instead, the
      //    fourth sweep's full reverse [B, d6, A, c6] / [D, C] gives A 275, B 55, C 330, D 110,
      //    both midpoints again 192.5. (Without C0 the agent's successors
      //    run a5, d5, b5, c5, rank 6 is [A, c6, d6, B] with both dummies between, and A 0,
      //    B 310, C 55, D 255 put the midpoints at 127.5 and 182.5, 55 px apart, more than a
      //    chip's width.)
      //  - Spacing: node to node 70 + 30 + 30 + 70 = 200, node to dummy 70 + 30 + 10 = 110.
      //    Brandes-Köpf up-left: blocks {c*, C}, {a5, A, ac7}, {d*, D}, {b5, B, bd7} at 0, 110,
      //    220, 330 (C→D 200 <= 220), so C 0, A 110, D 220, B 330; down-left the same.
      //    Up-right and down-right (mirrored, narrowest at 400 px, the others 470) give B and D
      //    0, A and C -220; aligned to their max, B 330, D 330, A 110, C 110 on the left scale.
      //    Mean of the middle two: A 110, B 330, C (0 + 110) / 2 = 55, D (220 + 330) / 2 = 275.
      //    (Aligning to an up-left pass instead gives the same four values.)
      //  - Default chip spots: centre x of A→D is (110 + 275) / 2 = 192.5, of B→C
      //    (330 + 55) / 2 = 192.5, the same point; y is the middle of the same row gap for both.
      //    Each "×2" chip is 10 + 2 x 8 = 26 x 20 flow px, so they overlap 26 x 20, on screen
      //    26z x 20z at zoom z (>= 7.8 x 6 px at React Flow's minZoom 0.3).
      //  - Drawn widths do not move these: React Flow centres every node on its position, so a
      //    node's drawn centre is its dagre x whatever its label's width.
      //  - Repaired spot. A→D is the earlier labelled edge, keeps its default (x 179.5..205.5,
      //    clear of nodes and of the topology labels, which sit on or above the A/B row) and
      //    B→C moves. B→C runs from x 330 to 55, x(t) = 330 - 275 (3t^2 - 2t^3). t = 1/2,
      //    15/32 (x 205.4) and 17/32 (x 179.6) leave every touching spot on A→D's chip by at
      //    least 0.1 px; at t = 14/32 x = 330 - 275 x 0.4067 = 218.1, and the chip pushed half
      //    its width right, x 218.1..244.1, y within 13 px of the gap's middle, is 12.6 px
      //    clear of A→D's chip and 15 px clear of each row of nodes (a 56 px gap for 38 px tall
      //    nodes). In the reversed order B→C runs 55 to 330: x(14/32) =
      //    55 + 275 x 0.4067 = 166.9, pushed half a chip left to 140.9..166.9, 12.6 px clear.
      const base = BigInt(Date.now() - 60_000) * MS;
      const at = (ms: number) => base + BigInt(ms) * MS;
      const tool = (spanId: string, parentSpanId: string, name: string, startMs: number, endMs: number) => ({
        spanId,
        parentSpanId,
        name,
        // fi.span.kind only: graph.node.* would switch the graph to its explicit-key strategy.
        attributes: { 'fi.span.kind': 'tool' },
        startTimeUnixNano: at(startMs),
        endTimeUnixNano: at(endMs),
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
        startTimeUnixNano: at(0),
        endTimeUnixNano: at(300),
        additionalSpans: [
          tool(ids.c0, ids.agent, names.toolC, 10, 35),
          tool(ids.a1, ids.agent, names.toolA, 30, 40),
          tool(ids.cInA1, ids.a1, names.toolC, 32, 38),
          tool(ids.d1, ids.agent, names.toolD, 50, 60),
          tool(ids.a2, ids.agent, names.toolA, 70, 80),
          tool(ids.d2, ids.agent, names.toolD, 90, 100),
          tool(ids.b1, ids.agent, names.toolB, 110, 120),
          tool(ids.dInB1, ids.b1, names.toolD, 112, 118),
          tool(ids.c1, ids.agent, names.toolC, 130, 140),
          tool(ids.b2, ids.agent, names.toolB, 150, 160),
          tool(ids.c2, ids.agent, names.toolC, 170, 180),
        ],
      });
      await testInfo.attach('seeded-trace', {
        body: JSON.stringify({ ...seeded, names, spanIds: ids }),
        contentType: 'application/json',
      });

      const keys = {
        toolA: nodeKey('tool', names.toolA),
        toolB: nodeKey('tool', names.toolB),
        toolC: nodeKey('tool', names.toolC),
        toolD: nodeKey('tool', names.toolD),
      };

      const projectId = await test.step('storage: spans FINAL hold every seeded span and the trace row exists', async () => {
        await expect
          .poll(async () => {
            const stored = await probe.tdb<{ id: string }>(
              'SELECT id FROM spans FINAL WHERE trace_id = {t:String} ORDER BY id',
              { t: seeded.traceId },
            );
            return stored.map((s) => s.id).sort();
          }, POLL.SPAN_VISIBLE)
          .toEqual([...seeded.spanIds].sort());
        await expect
          .poll(async () => {
            const traces = await probe.tdb<{ id: string }>('SELECT trace_id AS id FROM curated_traces FINAL WHERE trace_id = {t:UUID}', {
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
      const drawer = page
        .locator('.MuiDrawer-paper:visible')
        .filter({ has: page.getByText(seeded.traceId, { exact: true }) });
      const viewToggle = drawer.getByRole('tablist', { name: 'Agent graph view', exact: true });
      const asItRanTab = viewToggle.getByRole('tab', { name: 'As it ran', exact: true });
      const canvas = drawer.locator('.react-flow');
      const observedEdges = canvas.getByTestId('observed-order-edge');
      const observedLabels = canvas.getByTestId('observed-order-edge-label');
      const chip = (source: string, target: string) =>
        canvas.locator(
          `[data-testid="observed-order-edge-label"][data-source="${source}"][data-target="${target}"]`,
        );
      // @xyflow/react puts each node's id in data-id on its node wrapper.
      const graphNode = (key: string) => canvas.locator(`.react-flow__node[data-id="${key}"]`);

      await test.step('UI: the traces grid lists the seeded trace', async () => {
        await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces`, { waitUntil: 'domcontentloaded' });
        await expect(traceRow.locator('[col-id="trace_name"]')).toHaveText(names.root, { timeout: UI_READY });
      }, { timeout: UI_READY });

      await test.step('UI: open the trace drawer from the grid', async () => {
        await traceRow.locator('[col-id="trace_name"]').click();
        await expect(drawer.getByText('Agent Graph', { exact: true })).toBeVisible({ timeout: UI_READY });
      }, { timeout: UI_READY });

      await test.step('UI: As it ran draws A→D ×2 and B→C ×2', async () => {
        await asItRanTab.click();
        await expect(asItRanTab).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
        await expect(observedEdges).toHaveCount(CROSSING_OBSERVED_EDGES, { timeout: UI_READY });
        await expect(observedLabels).toHaveCount(2, { timeout: UI_READY });
        await expect(chip(keys.toolA, keys.toolD)).toHaveText('×2', { timeout: UI_READY });
        await expect(chip(keys.toolB, keys.toolC)).toHaveText('×2', { timeout: UI_READY });
      }, { timeout: UI_READY });

      await test.step('UI: the two crossing ×2 chips would overlap at their default spots and are drawn clear of each other', async () => {
        // The chips are placed from the layout boxes first and again once React Flow has
        // measured the nodes. Read both chips in one pass (so a viewport change cannot fall
        // between them) until two reads 250 ms apart agree.
        const readChips = () =>
          observedLabels.evaluateAll((elements) =>
            elements.map((element) => {
              const box = element.getBoundingClientRect();
              return {
                source: element.getAttribute('data-source'),
                target: element.getAttribute('data-target'),
                at: [element.getAttribute('data-label-x'), element.getAttribute('data-label-y')],
                rect: { left: box.left, right: box.right, top: box.top, bottom: box.bottom },
              };
            }),
          );
        let chips: Awaited<ReturnType<typeof readChips>> = [];
        let previous = '';
        await expect
          .poll(async () => {
            chips = await readChips();
            const current = JSON.stringify(chips);
            const settled = chips.length === 2 && current === previous;
            previous = current;
            return settled;
          }, { timeout: UI_READY, intervals: [250] })
          .toBe(true);
        await testInfo.attach('settled-chips', { body: JSON.stringify(chips), contentType: 'application/json' });

        // The fixture is what it claims: A and B on one row, C and D on the row below, in the
        // same left-to-right order (so A→D and B→C cross), and B drawn narrower than D.
        const boxes = await Promise.all(
          [keys.toolA, keys.toolB, keys.toolC, keys.toolD].map(async (key) => {
            const box = await graphNode(key).boundingBox();
            expect(box, `node ${key} is drawn`).not.toBeNull();
            return box!;
          }),
        );
        const [a, b, c, d] = boxes;
        await testInfo.attach('node-boxes', {
          body: JSON.stringify({ a, b, c, d }),
          contentType: 'application/json',
        });
        const centre = (box: { x: number; width: number }) => box.x + box.width / 2;
        expect(Math.abs(a.y - b.y), 'A and B share a row').toBeLessThan(1);
        expect(Math.abs(c.y - d.y), 'C and D share a row').toBeLessThan(1);
        expect(c.y, 'C and D sit below A and B').toBeGreaterThan(a.y + a.height);
        expect(centre(a), 'A and B are apart').not.toBeCloseTo(centre(b), 0);
        expect(Math.sign(centre(a) - centre(b)), 'A→D and B→C cross').toBe(Math.sign(centre(c) - centre(d)));
        expect(b.width, 'B is drawn narrower than D').toBeLessThan(d.width);

        await expect(chip(keys.toolA, keys.toolD)).toBeVisible({ timeout: UI_READY });
        await expect(chip(keys.toolB, keys.toolC)).toBeVisible({ timeout: UI_READY });
        expect(chips.map((entry) => `${entry.source}->${entry.target}`).sort()).toEqual(
          [`${keys.toolA}->${keys.toolD}`, `${keys.toolB}->${keys.toolC}`].sort(),
        );

        // Where each chip sits when the layout pass leaves it alone: the middle (t = 1/2) of its
        // edge's cubic, which for an edge from one row to the next is the midpoint of its two
        // handle points (observedOrderEdgePath.ts), at the size the chip is drawn. React Flow's pan
        // and zoom keep midpoints, so it is taken on screen, between the middle of the source
        // node's bottom side and the middle of the target node's top side (each handle sits half a
        // pixel outside its side, and the two half pixels cancel).
        const drawnChip = (source: string, target: string) => {
          const entry = chips.find((candidate) => candidate.source === source && candidate.target === target);
          expect(entry, `chip ${source}->${target} was read`).toBeDefined();
          return entry!.rect;
        };
        const defaultSpot = (source: typeof a, target: typeof a, drawn: ScreenRect): ScreenRect => {
          const x = (centre(source) + centre(target)) / 2;
          const y = (source.y + source.height + target.y) / 2;
          const halfWidth = (drawn.right - drawn.left) / 2;
          const halfHeight = (drawn.bottom - drawn.top) / 2;
          return { left: x - halfWidth, right: x + halfWidth, top: y - halfHeight, bottom: y + halfHeight };
        };
        const defaults = {
          aToD: defaultSpot(a, d, drawnChip(keys.toolA, keys.toolD)),
          bToC: defaultSpot(b, c, drawnChip(keys.toolB, keys.toolC)),
        };
        await testInfo.attach('default-chip-spots', { body: JSON.stringify(defaults), contentType: 'application/json' });
        // The fixture is a real collision: at their default spots the two chips overlap, so the
        // layout pass had to move at least one of them for the check below to pass.
        expect(
          screenRectsIntersect(defaults.aToD, defaults.bToC),
          'the two ×2 chips overlap at their default spots',
        ).toBe(true);

        const [first, second] = chips;
        expect(screenRectsIntersect(first.rect, second.rect), 'the two ×2 chips overlap on screen').toBe(false);
        await shot(page, testInfo, 'agent-graph-as-it-ran-crossing-chips');
      }, { timeout: UI_READY });
    } finally {
      await req.dispose();
      await checkBrowser();
    }
  },
);
