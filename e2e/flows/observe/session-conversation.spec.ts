import { randomBytes } from 'node:crypto';
import { request as pwRequest, type Request, type Response } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.project.traceSessionQuery: the session
// drawer's paged read (TracesDrawer.jsx queryFn, through readQuery).
const SESSION_QUERY = (id: string) => `/tracer/trace-session/${id}/query/`;
// frontend/src/utils/axios.js endpoints.project.getTrace: useGetTraceDetail
// (src/api/project/trace-detail.js), read by SessionToolCalls and TraceDetailDrawerV2.
const TRACE = (id: string) => `/tracer/trace/${id}/`;
// TracesDrawer.jsx queryFn: page_size 10; tracer/views/trace_session.py sets
// `next` when one more row than the page exists.
const PAGE_SIZE = 10;
const TRACE_COUNT = 2 * PAGE_SIZE;
// Seeded traces are 2 s apart and 500 ms long, so none overlap on the timeline.
const GAP_NS = 2_000_000_000n;
const LATENCY_MS = 500;
// The tool span sits on page 2, so its section exists only after the scroll.
const TOOL = 14;
const UI_READY = 60_000;
// One per page; the second carries the needle twice, once upper-cased, so a
// case-sensitive search or a per-turn count cannot produce the expected marks.
const NEEDLE_TURNS = [5, 16];
// Same viewport as OBS-E2E-056: a normal desktop, not an oversized one.
test.use({ viewport: { width: 1440, height: 900 } });

type ProjectRow = { id: string };
type SessionRow = { external_session_id: string; sid: string };
type SpanRow = { id: string; trace_id: string; observation_type: string; sid: string };
type SessionTraceRow = {
  trace_id: string; input: string; output: string;
  system_metrics: { total_latency_ms: number; start_time: string };
};
type SessionPage = { result: { response: SessionTraceRow[]; next: boolean; session_metadata: { total_traces: number } } };
type DetailSpan = { id: string; name: string; observation_type: string; input: unknown; output: unknown };
type DetailEntry = { observation_span: DetailSpan; children: DetailEntry[] };
type TraceDetail = { result: { observation_spans: DetailEntry[] } };
type Seed = {
  index: number; traceId: string; spanIds: string[]; toolSpanId: string | null;
  input: string; output: string; startNs: string;
};

// catalog-session-parity.spec.ts: the read goes out as POST JSON or GET params.
const pageOf = (r: Response) => {
  const req = r.request();
  const params = req.method() === 'POST' ? req.postDataJSON() : Object.fromEntries(new URL(r.url()).searchParams);
  return Number(params?.page_number);
};
const pathOf = (r: Request | Response) => new URL(r.url()).pathname;
// openrouter-usage.spec.ts (OBS-E2E-052): trace detail nests children under each entry.
const walk = (entries: DetailEntry[]): DetailSpan[] =>
  entries.flatMap(entry => [entry.observation_span, ...walk(entry.children ?? [])]);

test('OBS-E2E-072: a long session reads as one searchable conversation with a timeline, tool calls and trace links', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-072', area: 'observe',
    userGoal: 'A developer reads a long session as one conversation, finds a message by search, jumps to a trace on the timeline and inspects its tool calls and trace',
    steps: [
      'ingest a 20-trace session with increasing start times and one tool call',
      'open the session and read the first page of turns',
      'scroll the conversation to load the second page',
      'search a minted phrase and step through its matches',
      'jump to the tool trace from the timeline',
      'expand its tool calls, and those of a trace without any',
      'open another trace from its header',
    ],
    backendChecks: [
      'all 41 source spans keep the one session, and only the tool span has observation_type tool',
      'the two session-query pages return the 20 traces in start order, 10 then 10, with next true then false, and 500 ms latency',
      'tool calls are read from the trace detail only after the section is expanded, and match the stored tool span',
      'Open trace reads the exact trace and shows its root span',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two SPAN_VISIBLE polls (2 x 15 s) + nine UI_READY steps (9 x 60 s) + 60 s
  // seeding and I/O headroom = 630 s. No retries.
  test.setTimeout(630_000);
  page.setDefaultTimeout(UI_READY);
  const req = await pwRequest.newContext();
  try {
    const prefix = `e2e-obs72-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const projectName = `${prefix}-project`;
    const session = `${prefix}-session`;
    const needle = `${prefix}-needle`;
    const toolName = `${prefix}-lookup_order`;
    const toolArgs = { order_id: `${prefix}-order` };
    const toolResult = `${prefix}-tool-result`;
    const base = BigInt(Date.now() - 120_000) * 1_000_000n;

    // converter.go:newSpanIdentity reads session.id/user.id; the observe resource
    // hint is required for user identity (catalog-session-parity.spec.ts).
    // Root input.value/output.value become the trace's session messages
    // (session_detail.py: root messages win whenever the root carries content).
    const seeds: Seed[] = [];
    for (let i = 0; i < TRACE_COUNT; i++) {
      const attrs = { 'session.id': session, 'user.id': `${prefix}-user` };
      const rootSpanId = randomBytes(8).toString('hex');
      const toolSpanId = i === TOOL ? randomBytes(8).toString('hex') : null;
      const input = i === NEEDLE_TURNS[0] ? `${prefix}-user-${i} ${needle}`
        : i === NEEDLE_TURNS[1] ? `${prefix}-user-${i} ${needle.toUpperCase()} then ${needle}`
          : `${prefix}-user-${i}`;
      const output = `${prefix}-agent-${i}`;
      const start = base + BigInt(i) * GAP_NS;
      const seeded = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
        projectName, rootName: `${prefix}-trace-${i}`, rootSpanId,
        startTimeUnixNano: start, endTimeUnixNano: start + BigInt(LATENCY_MS) * 1_000_000n,
        resourceAttributes: { project_type: 'observe' },
        rootAttributes: { ...attrs, 'input.value': input, 'output.value': output },
        childAttributes: attrs,
        // harness/otlp-shapes.spec.ts: fi.span.kind 'tool' is stored as observation_type tool.
        additionalSpans: toolSpanId ? [{
          spanId: toolSpanId, parentSpanId: rootSpanId, name: toolName,
          attributes: { ...attrs, 'fi.span.kind': 'tool', 'input.value': JSON.stringify(toolArgs), 'output.value': toolResult },
        }] : [],
      });
      seeds.push({ index: i, traceId: seeded.traceId, spanIds: seeded.spanIds, toolSpanId, input, output, startNs: String(start) });
    }
    await testInfo.attach('seeded-traces', {
      body: JSON.stringify({ projectName, session, needle, toolName, seeds }), contentType: 'application/json',
    });
    const traceIds = seeds.map(s => s.traceId);
    const toolSeed = seeds[TOOL];

    const projects = await probe.pg<ProjectRow>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
      [projectName, actor.organizationId, actor.workspaceId]);
    expect(projects).toHaveLength(1);
    const projectId = projects[0].id;

    let sessions: SessionRow[] = [];
    await expect.poll(async () => {
      sessions = await probe.ch<SessionRow>(`SELECT external_session_id, toString(trace_session_id) AS sid
        FROM trace_sessions FINAL WHERE project_id = {p:UUID} AND is_deleted = 0`, { p: projectId });
      return sessions.map(s => s.external_session_id);
    }, POLL.SPAN_VISIBLE).toEqual([session]);
    const sid = sessions[0].sid;
    const expectedSpans = seeds.flatMap(s => s.spanIds.map(id => ({ id, trace_id: s.traceId, sid })))
      .sort((a, b) => a.id.localeCompare(b.id));
    expect(expectedSpans).toHaveLength(2 * TRACE_COUNT + 1);
    let spans: SpanRow[] = [];
    await expect.poll(async () => {
      spans = await probe.ch<SpanRow>(`SELECT id, trace_id, observation_type, toString(trace_session_id) AS sid
        FROM spans FINAL WHERE project_id = {p:UUID} ORDER BY id`, { p: projectId });
      return spans.map(s => ({ id: s.id, trace_id: s.trace_id, sid: s.sid }));
    }, POLL.SPAN_VISIBLE).toEqual(expectedSpans);
    // Only the seeded tool span is typed tool; the root's own type is not pinned.
    expect(spans.filter(s => s.observation_type === 'tool').map(s => s.id)).toEqual([toolSeed.toolSpanId]);
    await testInfo.attach('stored-session-spans', { body: JSON.stringify({ projectId, sid, spans }), contentType: 'application/json' });

    // Every trace-detail GET of a seeded trace, from before the drawer opens.
    const fetched: string[] = [];
    page.on('request', r => {
      if (r.method() !== 'GET') return;
      const id = traceIds.find(t => pathOf(r) === TRACE(t));
      if (id) fetched.push(id);
    });
    const fetchedOnce = () => [...new Set(fetched)];
    const sessionPage = (n: number) => page.waitForResponse(r => pathOf(r) === SESSION_QUERY(sid)
      && r.request().method() !== 'OPTIONS' && pageOf(r) === n, { timeout: UI_READY });
    const traceDetail = (traceId: string) => page.waitForResponse(r => pathOf(r) === TRACE(traceId)
      && r.request().method() === 'GET', { timeout: UI_READY });
    const drawer = page.locator('.MuiDrawer-paper:visible').filter({
      has: page.getByRole('tablist', { name: 'session drawer tabs' }),
    });
    const sections = drawer.getByTestId('session-trace');
    const sectionOf = (traceId: string) => drawer.locator(`[data-testid="session-trace"][data-trace-id="${traceId}"]`);
    // SessionToolCalls carries its trace's id on its own wrapper.
    const toolsOf = (traceId: string) => drawer.locator(`[data-testid="session-tool-calls"][data-trace-id="${traceId}"]`);
    const attrsOf = (locator: typeof sections, name: string) => locator.evaluateAll(
      (els, attr) => els.map(el => el.getAttribute(attr)), name);
    const turnKeys = (ids: string[]) => ids.flatMap(id => [`${id}:user`, `${id}:agent`]);
    const assertPage = (body: SessionPage, expected: Seed[], next: boolean) => {
      expect(body.result.response.map(r => r.trace_id)).toEqual(expected.map(s => s.traceId));
      expect(body.result.response.map(r => [r.input, r.output])).toEqual(expected.map(s => [s.input, s.output]));
      expect(body.result.next).toBe(next);
      expect(body.result.response.map(r => Number(r.system_metrics.total_latency_ms))).toEqual(expected.map(() => LATENCY_MS));
      // Spacing, not absolute instants: the ISO rendering's zone is not pinned here.
      const starts = body.result.response.map(r => Date.parse(r.system_metrics.start_time));
      expect(starts.slice(1).map((t, k) => t - starts[k])).toEqual(expected.slice(1).map(() => Number(GAP_NS / 1_000_000n)));
    };

    await test.step('UI: the Sessions grid lists the seeded session', async () => {
      await page.goto(`/dashboard/observe/${projectId}/sessions`, { waitUntil: 'domcontentloaded' });
      await expect.poll(() => page.locator('.ag-row [col-id="session_id"]:visible').evaluateAll(cells =>
        cells.map(cell => cell.closest('.ag-row')?.getAttribute('row-id'))), { timeout: UI_READY }).toEqual([sid]);
    }, { timeout: UI_READY });

    await test.step('UI/API: opening the session reads page 1 as ten trace sections of User/Agent turns', async () => {
      const first = sessionPage(0);
      await page.locator(`.ag-row[row-id="${sid}"] [col-id="session_id"]:visible`).click();
      const response = await first;
      expect(response.status()).toBe(200);
      const body: SessionPage = await response.json();
      assertPage(body, seeds.slice(0, PAGE_SIZE), true);
      expect(body.result.session_metadata.total_traces).toBe(TRACE_COUNT);
      await expect(drawer.getByRole('tab', { name: 'Session History', exact: true })).toBeVisible({ timeout: UI_READY });
      const firstIds = traceIds.slice(0, PAGE_SIZE);
      await expect.poll(() => attrsOf(sections, 'data-trace-id'), { timeout: UI_READY }).toEqual(firstIds);
      expect(await attrsOf(sections, 'data-trace-index')).toEqual(firstIds.map((_, i) => String(i)));
      // Each section renders its full trace ID exactly once.
      await expect(drawer.getByTestId('session-trace-id')).toHaveText(firstIds, { timeout: UI_READY });
      const turns = drawer.getByTestId('session-turn');
      expect(await attrsOf(turns, 'data-turn-key')).toEqual(turnKeys(firstIds));
      expect(await attrsOf(turns, 'data-role')).toEqual(firstIds.flatMap(() => ['user', 'agent']));
      await expect(drawer.getByTestId('session-turn-label')).toHaveText(firstIds.flatMap(() => ['User', 'Agent']), { timeout: UI_READY });
      await testInfo.attach('session-page-1', { body: JSON.stringify(body), contentType: 'application/json' });
    }, { timeout: UI_READY });

    await test.step('UI/API: scrolling to the end of the conversation reads page 2', async () => {
      const second = sessionPage(1);
      // Scrolling the stream fires TracesDrawer's useScrollEnd listener.
      await drawer.getByTestId('session-conversation-stream').evaluate(el => el.scrollTo({ top: el.scrollHeight }));
      const response = await second;
      expect(response.status()).toBe(200);
      const body: SessionPage = await response.json();
      assertPage(body, seeds.slice(PAGE_SIZE), false);
      await expect.poll(() => attrsOf(sections, 'data-trace-id'), { timeout: UI_READY }).toEqual(traceIds);
      await expect(drawer.getByTestId('session-trace-id')).toHaveText(traceIds, { timeout: UI_READY });
      expect(await attrsOf(drawer.getByTestId('session-turn'), 'data-turn-key')).toEqual(turnKeys(traceIds));
      await testInfo.attach('session-page-2', { body: JSON.stringify(body), contentType: 'application/json' });
    }, { timeout: UI_READY });

    const searchBox = drawer.getByRole('textbox', { name: 'Search messages', exact: true });
    const marks = drawer.getByTestId('session-search-match');
    const count = drawer.getByTestId('session-search-count');
    const expectActive = async (index: number, total: number) => {
      await expect(count).toHaveText(`${index + 1} of ${total}`, { timeout: UI_READY });
      expect(await attrsOf(marks, 'data-active')).toEqual(Array.from({ length: total }, (_, i) => String(i === index)));
      await expect(marks.nth(index)).toBeInViewport({ timeout: UI_READY });
    };
    await test.step('UI: a case-insensitive search marks the needle in exactly two loaded turns', async () => {
      await searchBox.fill(needle);
      await expect(count).toHaveText('3 matches', { timeout: UI_READY });
      await expect(marks).toHaveText([needle, needle.toUpperCase(), needle], { timeout: UI_READY });
      expect(await attrsOf(marks, 'data-match-index')).toEqual(['0', '1', '2']);
      expect(await marks.evaluateAll(els => els.map(el =>
        el.closest('[data-testid="session-turn"]')?.getAttribute('data-turn-key'))))
        .toEqual([`${seeds[NEEDLE_TURNS[0]].traceId}:user`, `${seeds[NEEDLE_TURNS[1]].traceId}:user`,
          `${seeds[NEEDLE_TURNS[1]].traceId}:user`]);
      // Both pages are loaded, so the search covers the whole session.
      await expect(drawer.getByTestId('session-search-scope-notice')).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('UI: Enter, Next/Previous match and Shift+Enter step through the matches and wrap', async () => {
      await searchBox.press('Enter');
      await expectActive(0, 3);
      await drawer.getByRole('button', { name: 'Next match', exact: true }).click();
      // Match 1 is in trace 16, on page 2.
      await expectActive(1, 3);
      await drawer.getByRole('button', { name: 'Next match', exact: true }).click();
      await expectActive(2, 3);
      await drawer.getByRole('button', { name: 'Next match', exact: true }).click();
      await expectActive(0, 3);
      // From the first match, Previous wraps to the last; Next would land on the second.
      await drawer.getByRole('button', { name: 'Previous match', exact: true }).click();
      await expectActive(2, 3);
      await searchBox.press('Shift+Enter');
      await expectActive(1, 3);
      // End on the first match, in trace 5, far above the tool trace.
      await searchBox.press('Shift+Enter');
      await expectActive(0, 3);
    }, { timeout: UI_READY });

    await test.step('UI: a timeline bar selects its trace and scrolls the conversation to it', async () => {
      const bars = drawer.getByTestId('session-timeline-bar');
      await expect(bars).toHaveCount(TRACE_COUNT, { timeout: UI_READY });
      expect(await attrsOf(bars, 'data-trace-id')).toEqual(traceIds);
      expect(await attrsOf(bars, 'data-trace-index')).toEqual(traceIds.map((_, i) => String(i)));
      // 2 s apart and 0.5 s long: no two traces overlap, so one lane holds them all.
      expect(await attrsOf(bars, 'data-lane')).toEqual(traceIds.map(() => '0'));
      const labels = await attrsOf(bars, 'aria-label');
      labels.forEach((label, i) => {
        expect(label?.startsWith(`Trace ${i + 1}, `)).toBe(true);
        expect(traceIds.filter(id => label?.includes(id))).toEqual([]);
      });
      // Stepping through matches never selects a trace; only the bar click below does.
      await expect.poll(() => attrsOf(sections, 'data-selected'), { timeout: UI_READY })
        .toEqual(traceIds.map(() => 'false'));
      expect(await attrsOf(bars, 'aria-pressed')).toEqual(traceIds.map(() => 'false'));
      await expect(sectionOf(toolSeed.traceId)).not.toBeInViewport({ timeout: UI_READY });
      await drawer.locator(`[data-testid="session-timeline-bar"][data-trace-id="${toolSeed.traceId}"]`).click();
      await expect.poll(() => attrsOf(bars, 'aria-pressed'), { timeout: UI_READY })
        .toEqual(traceIds.map((_, i) => String(i === TOOL)));
      expect(await attrsOf(sections, 'data-selected')).toEqual(traceIds.map((_, i) => String(i === TOOL)));
      await expect(sectionOf(toolSeed.traceId)).toBeInViewport({ timeout: UI_READY });
      // Reading the session never read any trace's detail.
      expect(fetchedOnce()).toEqual([]);
    }, { timeout: UI_READY });

    await test.step('UI/API: expanding the tool trace reads its detail and shows the stored tool call', async () => {
      const tools = toolsOf(toolSeed.traceId);
      const toggle = tools.getByRole('button', { name: 'Tool calls', exact: true });
      await expect(toggle).toHaveAttribute('aria-expanded', 'false', { timeout: UI_READY });
      expect(fetchedOnce()).toEqual([]);
      const pending = traceDetail(toolSeed.traceId);
      await toggle.click();
      const response = await pending;
      expect(response.status()).toBe(200);
      await expect(toggle).toHaveAttribute('aria-expanded', 'true', { timeout: UI_READY });
      const body: TraceDetail = await response.json();
      await testInfo.attach('tool-trace-detail', { body: JSON.stringify(body.result), contentType: 'application/json' });
      const detailSpans = walk(body.result.observation_spans);
      expect(detailSpans.map(s => s.id).sort()).toEqual([...toolSeed.spanIds].sort());
      expect(detailSpans.filter(s => s.observation_type === 'tool').map(s => ({ id: s.id, name: s.name, input: s.input, output: s.output })))
        .toEqual([{ id: toolSeed.toolSpanId, name: toolName, input: toolArgs, output: toolResult }]);
      const cards = tools.getByTestId('session-tool-calls-list').getByRole('button');
      await expect(cards).toHaveText([toolName, 'Tool result'], { timeout: UI_READY });
      const expanded: [string, string][] = [[toolName, JSON.stringify(toolArgs, null, 2)], ['Tool result', toolResult]];
      for (const [label, text] of expanded) {
        const header = tools.getByRole('button', { name: label, exact: true });
        await header.click();
        await expect(header).toHaveAttribute('aria-expanded', 'true', { timeout: UI_READY });
        // ToolCallCard's header controls its body; useId ids contain colons.
        const pre = tools.locator(`[id="${await header.getAttribute('aria-controls')}"] pre`);
        await expect(pre).toBeVisible({ timeout: UI_READY });
        await expect(pre).toHaveText(text, { timeout: UI_READY });
      }
      expect(fetchedOnce()).toEqual([toolSeed.traceId]);
    }, { timeout: UI_READY });

    await test.step('UI/API: a trace without tool spans says so after its detail is read', async () => {
      const empty = seeds[0];
      const tools = toolsOf(empty.traceId);
      const pending = traceDetail(empty.traceId);
      await tools.getByRole('button', { name: 'Tool calls', exact: true }).click();
      const response = await pending;
      expect(response.status()).toBe(200);
      const body: TraceDetail = await response.json();
      expect(walk(body.result.observation_spans).filter(s => s.observation_type === 'tool')).toEqual([]);
      await expect(tools.getByTestId('session-tool-calls-empty')).toHaveText('No tool calls in this trace', { timeout: UI_READY });
      await expect(tools.getByTestId('session-tool-calls-list')).toHaveCount(0, { timeout: UI_READY });
      expect(fetchedOnce()).toEqual([toolSeed.traceId, empty.traceId]);
    }, { timeout: UI_READY });

    await test.step('UI/API: Open trace opens that exact trace and shows its root span', async () => {
      // Trace 1: nothing in this flow has read its detail yet.
      const target = seeds[1];
      expect(fetchedOnce()).not.toContain(target.traceId);
      const pending = traceDetail(target.traceId);
      await sectionOf(target.traceId).getByRole('button', { name: 'Open trace', exact: true }).click();
      const response = await pending;
      expect(response.status()).toBe(200);
      const body: TraceDetail = await response.json();
      await testInfo.attach('opened-trace-detail', { body: JSON.stringify(body.result), contentType: 'application/json' });
      expect(walk(body.result.observation_spans).map(s => s.id).sort()).toEqual([...target.spanIds].sort());
      await expect(page.getByText(target.spanIds[0], { exact: true }).filter({ visible: true }).first())
        .toBeVisible({ timeout: UI_READY });
      expect(fetchedOnce()).toEqual([toolSeed.traceId, seeds[0].traceId, target.traceId]);
    }, { timeout: UI_READY });
  } finally {
    await req.dispose();
  }
});
