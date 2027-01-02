import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned off the running app: the project list request
// (observe-project-list.js readObserveProjectPage) and the bulk-delete call
// (ProjectWrapperView.jsx confirmDelete → endpoints.project.deleteObservePrototype
// = DELETE /tracer/project/, body { project_ids, project_type }). Backend:
// futureagi/tracer/views/project.py ProjectView.delete (soft-delete).
const PROJECT_LIST_PATH = '/tracer/project/list_projects/';
const DELETE_PATH = '/tracer/project/';
const UI_READY = 60_000;
// The background pass over deleted projects starts once a minute
// (retire-deleted-projects in futureagi/tfc/temporal/schedules/tracer.py).
const RETIRED = { timeout: 180_000, intervals: [1000, 2000, 5000] };

interface ProjectRow { id: string; name: string }
interface SpanCounts { total: string; live: string }

test('OBS-E2E-022: selecting projects and confirming bulk-delete removes them', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-022', area: 'observe',
    userGoal: 'A user selects projects from the Observe list and deletes them in bulk',
    steps: ['seed two projects with a shared prefix',
            'open the list and filter to that prefix',
            'select all rows on the page',
            'open the delete dialog, read what it says, and cancel it',
            'open it again and confirm the delete',
            'wait for the background pass over the deleted projects'],
    backendChecks: ['both seeded projects present in PG tracer_project before delete, org-scoped',
                    'select-all selects exactly the rows on the current page (both seeded)',
                    'cancelling the confirm dialog leaves both projects present',
                    'confirming sends DELETE /tracer/project/ with both ids and project_type=observe, and both rows are soft-deleted (gone from the list API)',
                    'the spans of both projects, live in ClickHouse before the delete, are marked deleted there by the scheduled pass'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(420_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const prefix = `e2e-obs22-${suffix}`;
  const alpha = `${prefix}-alpha`;
  const beta = `${prefix}-beta`;
  const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey };

  await Promise.all([
    sendTrace(req, { ...cfg, projectName: alpha }),
    sendTrace(req, { ...cfg, projectName: beta }),
  ]);
  await testInfo.attach('seeded', { body: JSON.stringify({ prefix, alpha, beta }), contentType: 'application/json' });

  const ids = await test.step('storage: both projects present pre-delete, org-scoped', async () => {
    const rows = await expectPoll(async () => probe.pg<ProjectRow>(
      'SELECT id, name FROM tracer_project WHERE name IN ($1, $2) AND organization_id = $3 AND deleted = false',
      [alpha, beta, actor.organizationId]), (r) => r.length === 2, POLL.SPAN_VISIBLE);
    return rows.map((r) => r.id).sort();
  });

  // The newest version of each span decides, as for every reader.
  const spanCounts = async (projectId: string) => {
    const [counts] = await probe.ch<SpanCounts>(
      `SELECT count() AS total, countIf(gone = 0) AS live
       FROM (SELECT argMax(is_deleted, _version) AS gone FROM spans
             WHERE project_id = {project:UUID}
             GROUP BY observation_type, service_name, start_time, trace_id, id)`,
      { project: projectId });
    return { total: Number(counts.total), live: Number(counts.live) };
  };

  await test.step('storage: both projects have live spans in ClickHouse pre-delete', async () => {
    for (const id of ids) {
      await expectPoll(() => spanCounts(id), (c) => c.live > 0, POLL.SPAN_VISIBLE);
    }
  });

  await test.step('UI: filter to the prefix and select every row on the page', async () => {
    await page.goto('/dashboard/observe', { waitUntil: 'domcontentloaded' });
    await expect(page.getByPlaceholder('Search')).toBeVisible({ timeout: UI_READY });
    // Both projects are already on the unfiltered list, so seeing them does not
    // mean the search applied. It applies 500 ms after the last key and clears
    // the selection (ObserveListView.jsx selectionScope), so select only once
    // the filtered list was requested.
    const filtered = page.waitForResponse(
      (r) => r.url().includes(PROJECT_LIST_PATH) && r.url().includes(`name=${encodeURIComponent(prefix)}`) && r.ok(),
      { timeout: UI_READY });
    await page.getByPlaceholder('Search').fill(prefix);
    await filtered;
    await expect(page.getByText(alpha)).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(beta)).toBeVisible({ timeout: UI_READY });
    // MUI DataGrid header select-all; scoped so it can't match a row checkbox.
    await page.getByRole('checkbox', { name: /select all/i }).check();
    // The selection toolbar reports the count as "N Selected".
    await expect(page.getByText(/2 selected/i)).toBeVisible({ timeout: UI_READY });
  });

  await test.step('UI (negative): cancelling the confirm dialog leaves both projects', async () => {
    await page.getByRole('button', { name: 'Delete' }).first().click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible({ timeout: UI_READY });
    // Two projects are selected, so the dialog speaks of several.
    await expect(dialog).toContainText(
      'The projects and their settings are removed right away. Cleanup of their traces, spans, evaluations, and scores continues in the background.');
    await dialog.getByRole('button', { name: /cancel/i }).click();
    await expect(dialog).toBeHidden({ timeout: UI_READY });
    const still = await probe.pg<ProjectRow>(
      'SELECT id FROM tracer_project WHERE id = ANY($1) AND deleted = false', [ids]);
    expect(still.map((r) => r.id).sort()).toEqual(ids);
  });

  await test.step('UI + API: confirming deletes both — DELETE carries both ids, rows soft-deleted', async () => {
    // Re-select unconditionally — check() is idempotent — so the confirm never
    // fires with an empty selection, whether or not closing the cancel dialog
    // cleared it.
    await page.getByRole('checkbox', { name: /select all/i }).check();
    await expect(page.getByText(/2 selected/i)).toBeVisible({ timeout: UI_READY });
    const deleted = page.waitForResponse(
      (r) => r.url().includes(DELETE_PATH) && r.request().method() === 'DELETE' && r.ok(),
      { timeout: UI_READY });
    await page.getByRole('button', { name: 'Delete' }).first().click();
    const dialog = page.getByRole('dialog');
    await dialog.getByRole('button', { name: 'Delete' }).click();
    const res = await deleted;
    const body = res.request().postDataJSON() as { project_ids: string[]; project_type: string };
    expect(body.project_type).toBe('observe');
    expect([...body.project_ids].sort()).toEqual(ids);

    const remaining = await expectPoll(async () => probe.apiList<ProjectRow>(PROJECT_LIST_PATH, {
      project_type: 'observe', name: prefix, page_number: 0, page_size: 100,
    }), (rows) => rows.filter((r) => ids.includes(r.id)).length === 0, POLL.SPAN_VISIBLE);
    expect(remaining.filter((r) => ids.includes(r.id))).toHaveLength(0);

    // The rows are soft-deleted (deleted=true), not hard-deleted — the list
    // endpoint filters deleted=false, so "gone from the API" alone would also
    // hold for a hard delete.
    const soft = await probe.pg<ProjectRow>(
      'SELECT id FROM tracer_project WHERE id = ANY($1) AND deleted = true', [ids]);
    expect(soft.map((r) => r.id).sort()).toEqual([...ids].sort());
  });

  await test.step('storage: the background pass marks the spans of both projects deleted', async () => {
    for (const id of ids) {
      const after = await expectPoll(() => spanCounts(id), (c) => c.live === 0, RETIRED);
      // Marked, not removed: the spans are still stored.
      expect(after.total).toBeGreaterThan(0);
    }
  });

  await req.dispose();
});

async function expectPoll<T>(
  fn: () => Promise<T>, ok: (v: T) => boolean, opts: { timeout: number; intervals?: number[] },
): Promise<T> {
  let last: T;
  await expect.poll(async () => { last = await fn(); return ok(last); }, opts).toBe(true);
  return last!;
}
