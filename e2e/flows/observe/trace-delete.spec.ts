import { request, type Locator, type Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// DeleteTracesDialog.jsx → utils/axios.js endpoints.project.deleteTraces →
// tracer/views/trace_delete.py ProjectTraceDeleteView.
const DELETE_PATH = (projectId: string) => `/tracer/project/${projectId}/traces/delete/`;
// APP_CONSTANTS.AG_GRID_SELECTION_COLUMN: the checkbox column of every Observe grid.
const SELECTION_COLUMN = 'ag-Grid-SelectionColumn';
// One browser action's first-paint budget; the local stack slows several-fold
// beside other workers, so not the 10s expect default.
const UI_READY = 60_000;
const SECOND_NS = 1_000_000_000n;

type LiveRow = { trace_id: string; n: string };
type AuditRow = { metadata: { source?: string; trace_ids?: string[]; count?: number } };

const visibleRowIds = async (grid: Locator) => [...new Set(
  (await grid.locator('.ag-row[row-id]').evaluateAll(
    (rows) => rows.map((row) => row.getAttribute('row-id'))))
    .filter((id): id is string => Boolean(id)))].sort();

const waitForDelete = (page: Page, projectId: string) => page.waitForResponse(
  (r) => new URL(r.url()).pathname === DELETE_PATH(projectId) && r.request().method() === 'POST',
  { timeout: UI_READY });

test('OBS-E2E-076: an owner deletes picked traces from the trace list Actions menu and one from the trace drawer', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-076', area: 'observe',
    userGoal: 'An organization owner removes unwanted traces from a project, several at once from the trace list and one from its trace drawer',
    steps: ['send three traces into a new project',
      "open the project's trace list and see all three",
      'tick two rows, open Actions and choose Delete 2 traces',
      'confirm Delete 2 traces in the dialog and see the success message and only the third row left',
      'open the third trace, press Delete trace in the drawer header and confirm',
      'see the drawer close and the trace list empty'],
    backendChecks: ['the list delete is one POST carrying exactly the two picked trace ids and confirm_count 2, answered 200 with deleted_count 2',
      'the two picked traces have no live span left in CH `spans` (argMax is_deleted by _version) while the third keeps its spans',
      'a PG accounts_audit_log traces.deleted row from the Observe UI names exactly the two picked ids',
      'after the drawer delete the third trace has no live span left in CH and its own audit row names it'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(300_000);
  const req = await request.newContext();
  try {
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const projectName = `e2e-obs76-${suffix}`;
    const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
      secretKey: actor.secretKey, projectName };
    const now = BigInt(Date.now()) * 1_000_000n;
    const traces: SeededTrace[] = [];
    for (const i of [0n, 1n, 2n]) {
      const start = now - (i + 1n) * SECOND_NS;
      traces.push(await sendTrace(req, { ...cfg, rootName: `e2e-obs76-${i}-${suffix}`,
        startTimeUnixNano: start, endTimeUnixNano: start + 50_000_000n }));
    }
    const [picked1, picked2, kept] = traces;
    const pickedIds = [picked1.traceId, picked2.traceId].sort();
    await testInfo.attach('seeded-traces', { body: JSON.stringify(traces), contentType: 'application/json' });

    const projectId = await test.step('storage: every seeded span is in ClickHouse', async () => {
      await expect.poll(async () => {
        const rows = await probe.ch<{ n: string }>(
          `SELECT count() AS n FROM spans FINAL WHERE trace_id IN (${traces.map((_, i) => `{t${i}:String}`).join(', ')})`,
          Object.fromEntries(traces.map((t, i) => [`t${i}`, t.traceId])));
        return Number(rows[0].n);
      }, POLL.SPAN_VISIBLE).toBe(traces.reduce((n, t) => n + t.spanIds.length, 0));
      const projects = await probe.pg<{ id: string }>(
        'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
        [projectName, actor.organizationId]);
      expect(projects).toHaveLength(1);
      return projects[0].id;
    });

    // Live spans per trace, as the delete counts them: the latest version of
    // each span, tombstones (is_deleted = 1) left out.
    const liveSpans = async () => Object.fromEntries((await probe.ch<LiveRow>(
      `SELECT trace_id, toString(count()) AS n FROM (
         SELECT trace_id, id FROM spans
         WHERE project_id = {p:UUID} AND trace_id IN (${traces.map((_, i) => `{t${i}:String}`).join(', ')})
         GROUP BY project_id, trace_id, id HAVING argMax(is_deleted, _version) = 0)
       GROUP BY trace_id`,
      { p: projectId, ...Object.fromEntries(traces.map((t, i) => [`t${i}`, t.traceId])) }))
      .map((r) => [r.trace_id, Number(r.n)]));
    const auditRows = () => probe.pg<AuditRow>(
      `SELECT metadata FROM accounts_audit_log
        WHERE organization_id = $1 AND action = 'traces.deleted' AND metadata->>'project_id' = $2
        ORDER BY created_at`,
      [actor.organizationId, projectId]);

    const grid = page.locator('.clean-data-table:visible');
    const ids = (list: SeededTrace[]) => list.map((t) => t.traceId).sort();

    await test.step('UI: the trace list shows all three traces', async () => {
      await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`,
        { waitUntil: 'domcontentloaded' });
      await expect.poll(() => visibleRowIds(grid), { timeout: UI_READY }).toEqual(ids(traces));
    });

    await test.step('UI: tick two rows and delete them from the Actions menu', async () => {
      for (const t of [picked1, picked2]) {
        await grid.locator(`.ag-row[row-id="${t.traceId}"] [col-id="${SELECTION_COLUMN}"] input[type="checkbox"]`)
          .click();
      }
      await expect(page.getByText('2 selected', { exact: true })).toBeVisible({ timeout: UI_READY });
      await page.getByRole('button', { name: 'Actions', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Delete 2 traces' }).click();
      const dialog = page.getByRole('dialog').filter({ hasText: "This can't be undone." });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      const response = waitForDelete(page, projectId);
      await dialog.getByRole('button', { name: 'Delete 2 traces', exact: true }).click();
      const answered = await response;
      const sent = answered.request().postDataJSON() as { trace_ids: string[]; confirm_count: number };
      const body = await answered.json();
      await testInfo.attach('list-delete', { body: JSON.stringify({ sent, status: answered.status(), body }),
        contentType: 'application/json' });
      expect(answered.status()).toBe(200);
      expect([...sent.trace_ids].sort()).toEqual(pickedIds);
      expect(sent.confirm_count).toBe(2);
      expect(body.deleted_count).toBe(2);
      await expect(page.getByText('2 traces deleted', { exact: true })).toBeVisible({ timeout: UI_READY });
      // Short on purpose: the list reads again right after the delete, not only
      // when its next automatic refresh is due.
      await expect.poll(() => visibleRowIds(grid), { timeout: 20_000 }).toEqual([kept.traceId]);
    });

    await test.step('storage: the two picked traces are gone, the third is live, and the delete is audited', async () => {
      await expect.poll(liveSpans, POLL.SPAN_VISIBLE).toEqual({ [kept.traceId]: kept.spanIds.length });
      const audits = await auditRows();
      await testInfo.attach('audit-after-list-delete', { body: JSON.stringify(audits), contentType: 'application/json' });
      expect(audits).toHaveLength(1);
      expect(audits[0].metadata.source).toBe('observe_ui');
      expect([...(audits[0].metadata.trace_ids || [])].sort()).toEqual(pickedIds);
    });

    await test.step('UI: delete the third trace from its drawer', async () => {
      await grid.locator(`.ag-row[row-id="${kept.traceId}"] [col-id="trace_name"]`).click({ timeout: UI_READY });
      const drawer = page.locator('.MuiDrawer-paper:visible');
      const trash = drawer.getByRole('button', { name: 'Delete trace', exact: true });
      await expect(trash).toBeEnabled({ timeout: UI_READY });
      await trash.click();
      const dialog = page.getByRole('dialog').filter({ hasText: "This can't be undone." });
      await expect(dialog).toBeVisible({ timeout: UI_READY });
      const response = waitForDelete(page, projectId);
      await dialog.getByRole('button', { name: 'Delete trace', exact: true }).click();
      const answered = await response;
      const sent = answered.request().postDataJSON() as { trace_ids: string[]; confirm_count: number };
      await testInfo.attach('drawer-delete', { body: JSON.stringify({ sent, status: answered.status(),
        body: await answered.json() }), contentType: 'application/json' });
      expect(answered.status()).toBe(200);
      expect(sent).toEqual({ trace_ids: [kept.traceId], confirm_count: 1 });
      await expect(page.getByText('Trace deleted', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(trash).toBeHidden({ timeout: UI_READY });
      await expect.poll(() => visibleRowIds(grid), { timeout: UI_READY }).toEqual([]);
    });

    await test.step('storage: the third trace is gone and its delete is audited', async () => {
      await expect.poll(liveSpans, POLL.SPAN_VISIBLE).toEqual({});
      const audits = await auditRows();
      expect(audits).toHaveLength(2);
      expect(audits[1].metadata.trace_ids).toEqual([kept.traceId]);
    });
  } finally {
    await req.dispose();
  }
});
