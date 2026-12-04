import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedParticipantsCall } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - A shared Error Feed issue's trace drawer: the stack has no Enterprise licence and no Error
//   Feed seeder, so a share link is only reachable through ERR-E2E-005's captured responses.
//   The drawer gives every read-only view (shared ones open with readOnly) no actions:
//   frontend/src/components/traceDetail/__tests__/TraceDetailDrawerV2.agentPlayground.test.jsx.
// - Postgres-seeded traces and the converter's node/prompt shapes:
//   futureagi/agent_playground/tests/views/test_trace_import.py and services/test_trace_to_graph.py.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Route and wire body, pinned from futureagi/agent_playground/urls.py (graph-from-trace) and
// agent_playground/serializers/trace_import.py (TraceToGraphRequestSerializer).
const FROM_TRACE = '/agent-playground/graphs/from-trace/';
// Menu label, pinned from frontend/src/components/traceDetail/TraceDetailDrawerV2.jsx (ACTION_ITEMS).
const ITERATE = 'Iterate in agent playground';
// The refusals' `detail`, pinned from agent_playground/views/trace_import.py and
// agent_playground/services/trace_to_graph.py (convert_trace_to_graph).
const NOT_FOUND = 'Trace not found';
const NO_LLM_SPANS = 'This trace contains no LLM spans to iterate on.';
// The graph's name and description, pinned from convert_trace_to_graph.
const graphName = (traceName: string) => `Iterate: ${traceName || 'Untitled Trace'}`;
const fromTrace = (traceId: string) => `Created from trace ${traceId}`;
// The newest-live-copy rule trace detail applies, pinned from
// futureagi/tracer/services/clickhouse/v2/span_reader.py (CHSpanReader.newest_trace_projects).
const NEWEST_COPY = `SELECT toString(project_id) AS project_id FROM (
    SELECT project_id, argMax(is_deleted, _version) AS latest_is_deleted, max(_version) AS latest_version
    FROM spans WHERE project_id IN ({a:UUID}, {b:UUID}) AND trace_id = {t:String}
    GROUP BY project_id, trace_id, id, start_time
  ) WHERE latest_is_deleted = 0 ORDER BY latest_version DESC, toString(project_id) DESC LIMIT 1`;
// Copy pinned from frontend/src/sections/simulate/environments/workspace/runs/detail/CallTracesPanel.jsx
// (the call's Traces tab, a row named by its root span) and lib/simulate-seed.ts (its root is
// "Returns coordinator").
const SEEDED_ROOT = 'Returns coordinator';

interface Created { result: { graph_id: string; version_id: string } }
interface Refusal { detail: string }

test(
  'AGENT-E2E-010: a collector trace opens in the agent playground from its trace view, only for its own workspace',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-010',
      area: 'agents',
      userGoal:
        "A developer opens a collector-ingested trace in Observe and iterates on it in the agent playground; the graph is built from the copy they were looking at, nobody outside their workspace can build it, and read-only trace views do not offer it",
      steps: [
        "send a trace with one LLM child to a minted project with owner A's org keys",
        "as A, open the project's traces, open the trace, and choose Actions then Iterate in agent playground",
        'land on the new graph in the agent playground',
        'send one trace id into two minted projects of A',
        "ask for the graph with no project, then open the trace in the other copy's project and iterate from there",
        "as owner B of another organisation, and as A scoped to A's other workspace, ask for A's trace",
        'send a trace whose only child is a chain span and ask for its graph',
        "seed a simulation call with a trace, open it from the run's Traces tab",
      ],
      backendChecks: [
        'the collector trace has spans and a curated traces row in ClickHouse and no Postgres tracer_trace row',
        "Iterate posts the trace id with the drawer's project, answers 201, and agent_playground_graph has the graph in A's organisation and workspace, named after the ClickHouse trace row, with exactly the trace's LLM span as its node",
        "with no project the graph is built from the copy the newest-live-copy rule picks in ClickHouse; with the drawer's project it is built from that project's copy",
        'B and A in the other workspace get 404 Trace not found, pinned or not, and no graph is made',
        'a trace with no LLM span in ClickHouse gets 400 with the no-LLM-spans message and no graph is made',
      ],
      browserChecks: [
        "the read-only trace drawer of a simulation call shows the span but no Actions button, where an Observe drawer has one",
      ],
    }),
  },
  async ({ browser, request, scopeActors, scopeProbe }, testInfo) => {
    // Seeding (four identities, four traces, one simulation call) + four SPAN_VISIBLE polls
    // (4 × 15 s) + nine UI_READY browser steps (3 per Iterate × 2, 3 for the read-only drawer)
    // + 120 s headroom.
    test.setTimeout(4 * 15_000 + 9 * UI_READY + 120_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const ownerA = scopeActors.ownerA;
    const ownerB = scopeActors.ownerB;
    const sibling = scopeActors.withWorkspace(ownerA, scopeActors.emptyWorkspace.id);
    const keysA = scopeActors.owners.find((one) => one.email === ownerA.email)!;
    // Node names are span names with .[]{} replaced, so the minted names avoid them.
    const names = {
      project: `e2e-agent10-${suffix}`,
      copies: { a: `e2e-agent10-a-${suffix}`, b: `e2e-agent10-b-${suffix}` },
      noLlm: `e2e-agent10-nollm-${suffix}`,
    };

    const send = (projectName: string, label: string, traceId: string, childKind = 'llm') =>
      sendTrace(request, {
        collectorUrl: E2E.collectorUrl, apiKey: keysA.apiKey, secretKey: keysA.secretKey,
        projectName, traceId, resourceAttributes: { project_type: 'observe' },
        rootName: `${label}-root`, childName: `${label}-call`,
        childAttributes: { 'fi.span.kind': childKind },
      });
    const projectId = async (projectName: string) => {
      const rows = await scopeProbe.pg<{ id: string }>(
        'SELECT id FROM tracer_project WHERE name=$1 AND organization_id=$2 AND workspace_id=$3',
        [projectName, ownerA.organizationId, ownerA.workspaceId]);
      expect(rows).toHaveLength(1);
      return rows[0].id;
    };
    // ClickHouse spans of one copy, once the collector has written both.
    const spansOf = async (project: string, traceId: string) => {
      let rows: { name: string; observation_type: string }[] = [];
      await expect.poll(async () => {
        rows = await scopeProbe.ch<{ name: string; observation_type: string }>(
          'SELECT name, observation_type FROM spans FINAL WHERE project_id={p:UUID} AND trace_id={t:String} AND is_deleted=0 ORDER BY name',
          { p: project, t: traceId });
        return rows.length;
      }, POLL.SPAN_VISIBLE).toBe(2);
      return rows;
    };
    // The curated traces row is a separate best-effort insert: poll it on its own.
    const traceRowName = async (project: string, traceId: string) => {
      let rows: { name: string }[] = [];
      await expect.poll(async () => {
        rows = await scopeProbe.ch<{ name: string }>(
          'SELECT name FROM traces FINAL WHERE id={t:UUID} AND project_id={p:UUID} AND is_deleted=0',
          { p: project, t: traceId });
        return rows.length;
      }, POLL.SPAN_VISIBLE).toBe(1);
      return rows[0].name;
    };
    const graphRow = (graphId: string) => scopeProbe.pg<{
      name: string; description: string; organization_id: string; workspace_id: string;
    }>(`SELECT name, description, organization_id::text AS organization_id, workspace_id::text AS workspace_id
          FROM agent_playground_graph WHERE id = $1`, [graphId]);
    const nodeNames = async (versionId: string) => (await scopeProbe.pg<{ name: string }>(
      'SELECT name FROM agent_playground_node WHERE graph_version_id = $1 AND deleted = false ORDER BY name',
      [versionId])).map((row) => row.name);
    const graphCount = async (traceId: string) => (await scopeProbe.pg<{ n: number }>(
      'SELECT count(*)::int AS n FROM agent_playground_graph WHERE description = $1', [fromTrace(traceId)]))[0].n;

    const context = await scopeActors.openContext(browser, ownerA);
    const page = await context.newPage();
    // The drawer is the one naming its trace id (as OBS-E2E-057).
    const drawerOf = (traceIdText: string) => page
      .locator('.MuiDrawer-paper:visible').filter({ has: page.getByText(traceIdText, { exact: true }) });

    // Observe traces → the trace's drawer → Actions → Iterate; returns the request and answer.
    const iterate = async (project: string, traceId: string) => {
      await test.step('open the trace from its project', async () => {
        await page.goto(`/dashboard/observe/${project}/llm-tracing?tab=traces`, { waitUntil: 'domcontentloaded' });
        await page.locator(`.clean-data-table:visible .ag-row[row-id="${traceId}"] [col-id="trace_name"]`)
          .click({ timeout: UI_READY });
        await expect(drawerOf(traceId)).toHaveCount(1, { timeout: UI_READY });
      }, { timeout: UI_READY });
      let sent: unknown;
      let created: Created['result'] = { graph_id: '', version_id: '' };
      await test.step('Actions → Iterate in agent playground', async () => {
        await drawerOf(traceId).getByRole('button', { name: 'Actions', exact: true }).click();
        const answered = page.waitForResponse((r) => new URL(r.url()).pathname === FROM_TRACE
          && r.request().method() === 'POST', { timeout: UI_READY });
        await page.getByRole('menuitem', { name: ITERATE, exact: true }).click();
        const response = await answered;
        sent = response.request().postDataJSON();
        expect(response.status()).toBe(201);
        created = (await response.json() as Created).result;
      }, { timeout: UI_READY });
      await test.step('land on the new graph', async () => {
        await expect(page).toHaveURL(
          new RegExp(`/dashboard/agents/playground/${created.graph_id}/build\\?version=${created.version_id}$`),
          { timeout: UI_READY });
      }, { timeout: UI_READY });
      return { sent, created };
    };

    // ── (i) A collector trace opens in the agent playground ────────────────────────────────
    const single = await send(names.project, names.project, randomUUID());
    const project = await projectId(names.project);
    await testInfo.attach('seeded-collector-trace', { contentType: 'application/json',
      body: JSON.stringify({ single, project, organizationId: ownerA.organizationId, workspaceId: ownerA.workspaceId }) });

    const spans = await spansOf(project, single.traceId);
    const llmSpans = spans.filter((row) => row.observation_type === 'llm').map((row) => row.name);
    expect(llmSpans).toEqual([`${names.project}-call`]);
    const singleName = await traceRowName(project, single.traceId);
    // The point of the flow: nothing in Postgres for a collector trace.
    expect((await scopeProbe.pg<{ n: number }>(
      'SELECT count(*)::int AS n FROM tracer_trace WHERE id = $1', [single.traceId]))[0].n).toBe(0);

    const opened = await iterate(project, single.traceId);
    expect(opened.sent).toEqual({ trace_id: single.traceId, project_id: project });
    await testInfo.attach('graph-from-collector-trace', { contentType: 'application/json', body: JSON.stringify(opened) });
    expect(await graphRow(opened.created.graph_id)).toEqual([{
      name: graphName(singleName), description: fromTrace(single.traceId),
      organization_id: ownerA.organizationId, workspace_id: ownerA.workspaceId,
    }]);
    expect(await nodeNames(opened.created.version_id)).toEqual(llmSpans);

    // ── (ii) One trace id in two projects: the rule picks one, project_id pins ─────────────
    const sharedTraceId = randomUUID();
    const copies = {
      a: await send(names.copies.a, names.copies.a, sharedTraceId),
      b: await send(names.copies.b, names.copies.b, sharedTraceId),
    };
    const copyProjects = { a: await projectId(names.copies.a), b: await projectId(names.copies.b) };
    await testInfo.attach('seeded-shared-trace-id', { contentType: 'application/json',
      body: JSON.stringify({ sharedTraceId, copies, copyProjects }) });
    for (const side of ['a', 'b'] as const) {
      expect((await spansOf(copyProjects[side], sharedTraceId))
        .filter((row) => row.observation_type === 'llm').map((row) => row.name)).toEqual([`${names.copies[side]}-call`]);
    }
    const copyNames = {
      a: await traceRowName(copyProjects.a, sharedTraceId),
      b: await traceRowName(copyProjects.b, sharedTraceId),
    };
    const newest = await scopeProbe.ch<{ project_id: string }>(NEWEST_COPY,
      { a: copyProjects.a, b: copyProjects.b, t: sharedTraceId });
    expect(newest).toHaveLength(1);
    expect([copyProjects.a, copyProjects.b]).toContain(newest[0].project_id);
    const winner = newest[0].project_id === copyProjects.a ? 'a' : 'b';
    const loser = winner === 'a' ? 'b' : 'a';

    const unpinned = await scopeActors.send<Created>(ownerA, 'POST', FROM_TRACE, { trace_id: sharedTraceId });
    await testInfo.attach('graph-unpinned', { contentType: 'application/json', body: JSON.stringify({ winner, unpinned }) });
    expect(unpinned.status).toBe(201);
    expect(await nodeNames(unpinned.body.result.version_id)).toEqual([`${names.copies[winner]}-call`]);
    expect((await graphRow(unpinned.body.result.graph_id))[0].name).toBe(graphName(copyNames[winner]));

    // The drawer of the other copy's project pins that copy.
    const pinned = await iterate(copyProjects[loser], sharedTraceId);
    await testInfo.attach('graph-pinned', { contentType: 'application/json', body: JSON.stringify({ loser, pinned }) });
    expect(pinned.sent).toEqual({ trace_id: sharedTraceId, project_id: copyProjects[loser] });
    expect(await nodeNames(pinned.created.version_id)).toEqual([`${names.copies[loser]}-call`]);
    expect((await graphRow(pinned.created.graph_id))[0].name).toBe(graphName(copyNames[loser]));

    // ── (iii) Another organisation or workspace gets 404 ──────────────────────────────────
    const refusals: [string, ScopeActor, Record<string, string>][] = [
      ["B, A's trace", ownerB, { trace_id: single.traceId }],
      ["B, A's trace pinned to A's project", ownerB, { trace_id: single.traceId, project_id: project }],
      ["A in the other workspace, A's trace", sibling, { trace_id: single.traceId }],
      ["A in the other workspace, pinned to A's project", sibling, { trace_id: single.traceId, project_id: project }],
    ];
    const answered: { label: string; status: number; detail: string }[] = [];
    for (const [label, actor, body] of refusals) {
      const answer = await scopeActors.send<Refusal>(actor, 'POST', FROM_TRACE, body);
      answered.push({ label, status: answer.status, detail: answer.body.detail });
    }
    await testInfo.attach('refusals', { contentType: 'application/json', body: JSON.stringify(answered) });
    expect(answered).toEqual(refusals.map(([label]) => ({ label, status: 404, detail: NOT_FOUND })));
    // Only case (i)'s own graph exists for this trace.
    expect(await graphCount(single.traceId)).toBe(1);

    // ── (iv) No eligible LLM span gets a clear 400 ─────────────────────────────────────────
    const noLlm = await send(names.noLlm, names.noLlm, randomUUID(), 'chain');
    const noLlmProject = await projectId(names.noLlm);
    await testInfo.attach('seeded-no-llm-trace', { contentType: 'application/json', body: JSON.stringify({ noLlm, noLlmProject }) });
    expect((await spansOf(noLlmProject, noLlm.traceId)).filter((row) => row.observation_type === 'llm')).toEqual([]);
    const refused = await scopeActors.send<Refusal>(ownerA, 'POST', FROM_TRACE,
      { trace_id: noLlm.traceId, project_id: noLlmProject });
    await testInfo.attach('no-llm-answer', { contentType: 'application/json', body: JSON.stringify(refused) });
    expect({ status: refused.status, detail: refused.body.detail }).toEqual({ status: 400, detail: NO_LLM_SPANS });
    expect(await graphCount(noLlm.traceId)).toBe(0);

    // ── (v) A read-only trace view offers no action ────────────────────────────────────────
    const call = seedParticipantsCall({ organizationId: ownerA.organizationId, workspaceId: ownerA.workspaceId });
    await testInfo.attach('seeded-simulation-call', { contentType: 'application/json', body: JSON.stringify(call) });
    // The drawer names the trace by its id (as SIM-E2E-009).
    const readOnly = page.locator('.MuiDrawer-paper:visible')
      .filter({ has: page.getByText(call.traceId.slice(0, 24)) });
    await test.step("open the call's Traces tab", async () => {
      await page.goto(`/dashboard/simulate/environments/${call.environmentId}/runs/${call.runTestId}/${call.testExecutionId}?rowId=${call.callExecutionId}`);
      await page.getByRole('tab', { name: 'Traces', exact: true }).click({ timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open the trace read-only', async () => {
      await page.getByRole('button', { name: new RegExp(`^${SEEDED_ROOT}`) }).click({ timeout: UI_READY });
      await expect(readOnly).toHaveCount(1, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('the span shows, with no Actions', async () => {
      await expect(readOnly.getByText(SEEDED_ROOT, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      await expect(readOnly.getByRole('button', { name: 'Actions', exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });
  },
);
