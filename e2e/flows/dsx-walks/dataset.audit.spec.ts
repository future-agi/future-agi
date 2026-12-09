import type { Locator, Page } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// BASE c30094740b1996242aab67d5a24c7c5f4f10a1c7.
// DatasetHeaderBar.jsx:439-446,641-647; AuditDrawer.jsx; dataset_audit.py.
// The candidate must claim dataset.audit. No launch overrides or API fixtures.
const AUDIT = '/model-hub/audit/';
const CREATE = '/model-hub/develops/create-dataset-manually/';
const versions = (id: string) => `/model-hub/datasets/${id}/versions/`;
const NOTICE = 'Incomplete history: access, sharing, reviews, evaluator changes and run '
  + 'controls are not recorded. Row deletions and run starts retain snapshots; '
  + 'previously purged history cannot be recovered. Older versions use surviving '
  + 'records; membership history is best-effort. '
  + 'Zero matches do not establish that no action occurred.';

type Entry = {
  id: string; at: string; action: string; action_label: string;
  actor: { id: string; name: string; kind: string };
  scope: { kind: string; id: string; name: string };
  target: { kind: string; id: string; label: string | null };
  summary: string; changes: { before?: Record<string, unknown>; after?: Record<string, unknown> };
  diff: { field: string; before: string; after: string }[]; note: string | null; source: string;
};
type AuditPage = {
  entries: Entry[]; total: number; next_cursor: string | null; page_size: number;
  scope: { kind: string; id: string; name: string };
  coverage: { complete: boolean; notice: string; unrecorded_actions: string[] };
};
type Seed = { id: string; name: string; row: string; column: string };
type Saved = { id: string; dataset: string; description: string; actor: string };
type StoredLog = {
  id: string; audit_id: string; organization_id: string; workspace_id: string;
  dataset_id: string; dataset_name: string; actor_id: string; actor_name: string;
  action: string; target_id: string; changes: Entry['changes'];
};

function readFromUI(page: Page, scope: string, matches: (params: URLSearchParams) => boolean = () => true) {
  return page.waitForResponse(response => {
    const url = new URL(response.url());
    return response.request().method() === 'GET' && url.pathname === AUDIT
      && url.searchParams.get('scope') === scope && matches(url.searchParams);
  });
}

async function openFromList(page: Page, seed: Seed) {
  await page.goto('/dashboard/develop', { waitUntil: 'domcontentloaded' });
  await page.getByRole('textbox', { name: 'Search datasets', exact: true }).fill(seed.name);
  const grid = page.getByRole('grid', { name: 'Datasets', exact: true });
  await grid.getByRole('link', { name: seed.name, exact: true }).click();
  await expect.poll(() => new URL(page.url()).pathname).toBe(`/dashboard/develop/${seed.id}`);
  await page.getByRole('button', { name: 'More dataset actions', exact: true }).click();
  const pending = readFromUI(page, `dataset:${seed.id}`);
  await page.getByRole('menuitem', { name: /^Audit log/ }).click();
  const response = await pending;
  expect(response.status()).toBe(200);
  const panel = page.getByTestId('audit-drawer');
  await expect(panel).toBeVisible();
  await expect(panel.getByText(`Audit log · ${seed.name}`, { exact: true })).toBeVisible();
  return response.json() as Promise<AuditPage>;
}

async function expectEntries(panel: Locator, entries: Entry[], total: number) {
  await expect(panel.getByText(`${total} ${total === 1 ? 'entry' : 'entries'}`, { exact: true })).toBeVisible();
  await expect(panel.getByTestId('audit-entry')).toHaveCount(entries.length);
  await expect(panel.getByTestId('audit-entry').locator('b')).toHaveText(
    entries.map(entry => `${entry.actor?.name ?? 'Someone'} ${entry.action_label}`));
  for (const [index, entry] of entries.entries())
    await expect(panel.getByTestId('audit-entry').nth(index)).toContainText(entry.summary);
  await expect(panel.getByRole('alert')).toHaveText(NOTICE);
}

// Independent CSV expectation: no imports from the product's writer/model.
function csvOf(entries: Entry[]) {
  const quote = (value: unknown) => {
    const text = value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value);
    return /[",\r\n]/.test(text) || /^\s|\s$/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
  };
  return ['When,Person,Action,Where,What,Summary,Before,After,Note', ...entries.map(entry => [
    entry.at, entry.actor?.name ?? '', entry.action_label, entry.scope.name,
    entry.target.label ?? entry.target.id, entry.summary, entry.changes.before,
    entry.changes.after, entry.note,
  ].map(quote).join(','))].join('\r\n') + '\r\n';
}

test('@DSX-WALK-COLLAB-16: Read, filter and export recorded dataset history without exposing another organization.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-COLLAB-16', area: 'dsx-walks',
    userGoal: 'Reach dataset and workspace audit logs, inspect saved changes and export only the selected recorded history.',
    steps: [
      'seed named datasets in two organizations, an empty-history dataset, 52 versions and one row deletion through APIs',
      'open the dataset from the landing list and its Audit log menu; load the next page and expand before/after details',
      'filter Action, Person and Period and download the complete filtered recorded CSV',
      'reopen after reload, inspect a genuine empty history and reach workspace Audit log through settings navigation',
      'open tenant B history and refuse foreign reads and writes without changing either tenant',
    ],
    backendChecks: [
      'Postgres dataset/version ownership and audit snapshots match every API entry and exported version',
      'pagination returns all 52 distinct recorded entries and the filtered CSV contains exactly 51 saved versions',
      'foreign dataset/workspace scopes return 404, non-admin workspace audit returns 403, audit mutations return 405',
      'tenant B cannot create a version on tenant A; dataset, version, row and audit snapshots remain unchanged',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  const prefix = `${scopes.prefix}-audit`;
  const seeds: Seed[] = [];
  for (const [actor, suffix] of [[a, 'a'], [b, 'b'], [a, 'empty']] as const) {
    const name = `${prefix}-${suffix}`;
    const created = await scopes.send<{ status: boolean; result: { dataset_id: string } }>(actor, 'POST', CREATE, {
      dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: 1, number_of_columns: 1,
      columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    expect(created.status).toBe(200);
    expect(created.body.status).toBe(true);
    const id = created.body.result.dataset_id;
    await testInfo.attach(`seed-dataset-${suffix}`, { contentType: 'application/json', body: JSON.stringify({
      id, name, organization: actor.organizationId, workspace: actor.workspaceId,
    }) });
    const table = await actor.api.get<{ result: {
      table: { row_id: string }[]; column_config: { id: string; name: string }[];
    } }>(`/model-hub/develops/${id}/get-dataset-table/`);
    expect(table.result.table).toHaveLength(1);
    expect(table.result.column_config).toHaveLength(1);
    const seed = { id, name, row: table.result.table[0].row_id, column: table.result.column_config[0].id };
    seeds.push(seed);
    await testInfo.attach(`seed-table-${suffix}`, { contentType: 'application/json', body: JSON.stringify(seed) });
  }
  const [own, foreign, empty] = seeds;
  const saved: Saved[] = [];
  for (const [actor, seed, count] of [[a, own, 51], [b, foreign, 1]] as const) {
    for (let index = 0; index < count; index++) {
      const description = `${seed.name}-snapshot-${String(index).padStart(2, '0')}`;
      const response = await scopes.send<{ result: { id: string } }>(actor, 'POST', versions(seed.id), {
        items: [], description,
      });
      expect(response.status).toBe(201);
      const version = { id: response.body.result.id, dataset: seed.id, description, actor: actor.userId };
      saved.push(version);
      await testInfo.attach(`seed-version-${saved.length}`, { contentType: 'application/json', body: JSON.stringify(version) });
    }
  }
  expect((await scopes.send(a, 'DELETE', `/model-hub/develops/${own.id}/delete_row/`, {
    row_ids: [own.row],
  })).status).toBe(200);

  const storage = async () => ({
    datasets: await probe.pg<{ id: string; name: string; organization_id: string; workspace_id: string; deleted: boolean }>(
      'SELECT id, name, organization_id, workspace_id, deleted FROM model_hub_dataset WHERE id=ANY($1::uuid[]) ORDER BY id',
      [seeds.map(seed => seed.id)]),
    versions: await probe.pg<{ id: string; dataset_id: string; organization_id: string; workspace_id: string;
      created_by_id: string; description: string; deleted: boolean }>(
      `SELECT id, dataset_id, organization_id, workspace_id, created_by_id, description, deleted
       FROM model_hub_dataset_version WHERE dataset_id=ANY($1::uuid[]) ORDER BY id`, [seeds.map(seed => seed.id)]),
    logs: await probe.pg<StoredLog>(
      `SELECT id, COALESCE(metadata->>'record_id', 'log:' || id::text) AS audit_id, organization_id,
         metadata->>'workspace_id' AS workspace_id, metadata->>'dataset_id' AS dataset_id,
         metadata->>'dataset_name' AS dataset_name, metadata->>'actor_id' AS actor_id,
         metadata->>'actor_name' AS actor_name, action, target_id, changes
       FROM accounts_audit_log WHERE metadata->>'dataset_id'=ANY($1::text[]) ORDER BY id`, [seeds.map(seed => seed.id)]),
    rows: await probe.pg<{ id: string; dataset_id: string; deleted: boolean }>(
      'SELECT id, dataset_id, deleted FROM model_hub_row WHERE dataset_id=ANY($1::uuid[]) ORDER BY id',
      [seeds.map(seed => seed.id)]),
  });
  const before = await storage();
  expect(before.datasets).toHaveLength(3);
  expect(before.versions).toHaveLength(52);
  expect(before.logs).toHaveLength(53);
  for (const [actor, seed] of [[a, own], [b, foreign], [a, empty]] as const) {
    expect(before.datasets.find(row => row.id === seed.id)).toEqual({ id: seed.id, name: seed.name,
      organization_id: actor.organizationId, workspace_id: actor.workspaceId, deleted: false });
  }
  for (const version of saved) {
    const actor = version.dataset === own.id ? a : b;
    expect(before.versions.find(row => row.id === version.id)).toEqual({ id: version.id,
      dataset_id: version.dataset, organization_id: actor.organizationId, workspace_id: actor.workspaceId,
      created_by_id: actor.userId, description: version.description, deleted: false });
  }
  expect(before.rows.find(row => row.id === own.row)).toEqual({ id: own.row, dataset_id: own.id, deleted: true });
  await testInfo.attach('seeded-audit-record-ids', { contentType: 'application/json', body: JSON.stringify(
    before.logs.map(({ id, audit_id, dataset_id, target_id }) => ({ id, audit_id, dataset_id, target_id }))) });

  const complete = await a.api.get<AuditPage>(AUDIT, { scope: `dataset:${own.id}`, page_size: 200 });
  expect(complete).toMatchObject({ total: 52, next_cursor: null, coverage: { complete: false, notice: NOTICE },
    scope: { kind: 'dataset', id: own.id, name: own.name } });
  expect(complete.entries).toHaveLength(52);
  expect(new Set(complete.entries.map(entry => entry.id)).size).toBe(52);
  for (const entry of complete.entries) {
    const log = before.logs.find(row => row.audit_id === entry.id);
    expect(log).toBeDefined();
    expect(log).toMatchObject({ organization_id: a.organizationId, workspace_id: a.workspaceId,
      dataset_id: own.id, dataset_name: own.name, actor_id: a.userId,
      action: entry.action, target_id: entry.target.id, changes: entry.changes });
    expect(entry.actor).toEqual({ id: a.userId, name: log!.actor_name, kind: 'user' });
    expect(entry.scope).toEqual({ kind: 'dataset', id: own.id, name: own.name });
    expect(entry.source).toBe('log');
    if (entry.action === 'dataset.version_saved') {
      const version = saved.find(row => row.id === entry.target.id)!;
      expect(version).toBeDefined();
      expect(entry).toMatchObject({ action_label: 'saved a version', summary: version.description,
        changes: { after: { description: version.description } },
        diff: [{ field: 'description', before: '—', after: version.description }] });
    } else {
      expect(entry).toMatchObject({ action: 'dataset.rows_deleted', action_label: 'deleted rows',
        target: { kind: 'row', id: own.row }, diff: [{ field: 'deleted', before: 'false', after: 'true' }] });
    }
  }
  const expectedVersions = complete.entries.filter(entry => entry.action === 'dataset.version_saved');
  expect(expectedVersions).toHaveLength(51);

  const context = await scopes.openContext(browser, a);
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    return ['localhost', '127.0.0.1'].includes(url.hostname) || ['data:', 'blob:'].includes(url.protocol)
      ? route.continue() : route.abort('blockedbyclient');
  });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(60_000);
    await page.setViewportSize({ width: 1600, height: 1000 });
    const first = await openFromList(page, own);
    expect(first.total).toBe(52);
    expect(first.entries).toEqual(complete.entries.slice(0, 50));
    expect(first.next_cursor).toEqual(expect.any(String));
    const panel = page.getByTestId('audit-drawer');
    await expectEntries(panel, first.entries, 52);
    const next = readFromUI(page, `dataset:${own.id}`, params => params.get('cursor') === first.next_cursor);
    await panel.getByRole('button', { name: 'Show more', exact: true }).click();
    const nextResponse = await next;
    expect(nextResponse.status()).toBe(200);
    const last = await nextResponse.json() as AuditPage;
    expect(last.entries).toEqual(complete.entries.slice(50));
    expect(last.next_cursor).toBeNull();
    await expectEntries(panel, complete.entries, 52);
    await expect(panel.getByRole('button', { name: 'Show more', exact: true })).toHaveCount(0);

    const newest = expectedVersions[0];
    const entryRow = panel.getByTestId('audit-entry').filter({ hasText: newest.summary });
    await entryRow.getByRole('button').click();
    await expect(entryRow.getByRole('button')).toHaveAttribute('aria-expanded', 'true');
    const diff = entryRow.getByTestId('audit-diff');
    for (const text of ['Before', 'After', 'description', '—', newest.summary])
      await expect(diff.getByText(text, { exact: true })).toBeVisible();

    const filtered = readFromUI(page, `dataset:${own.id}`, params => params.get('action') === 'dataset.version_saved');
    await panel.getByRole('combobox', { name: 'Action', exact: true }).click();
    await page.getByRole('option', { name: 'Versions (51)', exact: true }).click();
    expect((await filtered).status()).toBe(200);
    await expectEntries(panel, expectedVersions.slice(0, 50), 51);
    const personRead = readFromUI(page, `dataset:${own.id}`, params => params.get('actor') === a.userId);
    await panel.getByRole('combobox', { name: 'Person', exact: true }).click();
    await page.getByRole('option', { name: newest.actor.name, exact: true }).click();
    expect((await personRead).status()).toBe(200);
    const allTime = readFromUI(page, `dataset:${own.id}`, params => !params.has('since')
      && params.get('actor') === a.userId && params.get('action') === 'dataset.version_saved');
    await panel.getByRole('combobox', { name: 'Period', exact: true }).click();
    await page.getByRole('option', { name: 'All time', exact: true }).click();
    expect((await allTime).status()).toBe(200);
    await expectEntries(panel, expectedVersions.slice(0, 50), 51);

    // Export before loading the second filtered UI page: it must include all 51.
    const exportRead = readFromUI(page, `dataset:${own.id}`, params => params.get('page_size') === '100');
    const downloading = page.waitForEvent('download');
    await panel.getByRole('button', { name: 'Export recorded CSV', exact: true }).click();
    const exported = await exportRead;
    expect(exported.status()).toBe(200);
    const exportParams = new URL(exported.url()).searchParams;
    expect(Object.fromEntries(exportParams)).toEqual({ scope: `dataset:${own.id}`,
      action: 'dataset.version_saved', actor: a.userId, page_size: '100' });
    const download = await downloading;
    expect(download.suggestedFilename()).toBe(`recorded-audit-log-${own.name}.csv`);
    const stream = await download.createReadStream();
    expect(stream).not.toBeNull();
    const chunks: Buffer[] = [];
    for await (const chunk of stream!) chunks.push(Buffer.from(chunk));
    expect(Buffer.concat(chunks).toString('utf8')).toBe(csvOf(expectedVersions));
    await expect(page.getByText(`Saved recorded-audit-log-${own.name}.csv · 51 entries · incomplete history`,
      { exact: true })).toBeVisible();
    await panel.getByRole('button', { name: 'Close audit log', exact: true }).click();
    await expect(panel).toHaveCount(0);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'More dataset actions', exact: true }).click();
    const reopened = readFromUI(page, `dataset:${own.id}`);
    await page.getByRole('menuitem', { name: /^Audit log/ }).click();
    expect((await reopened).status()).toBe(200);
    await expectEntries(panel, complete.entries.slice(0, 50), 52);
    await panel.getByRole('button', { name: 'Close audit log', exact: true }).click();

    const emptyRead = await openFromList(page, empty);
    expect(emptyRead).toMatchObject({ entries: [], total: 0, next_cursor: null, coverage: { complete: false } });
    await expectEntries(panel, [], 0);
    await expect(panel.getByText('No recorded events match these filters.', { exact: true })).toBeVisible();
    await expect(panel.getByTestId('audit-export-csv')).toBeDisabled();
    await panel.getByRole('button', { name: 'Close audit log', exact: true }).click();

    await page.goto(`/dashboard/settings/workspace/${a.workspaceId}/general`, { waitUntil: 'domcontentloaded' });
    const workspaceRead = readFromUI(page, `workspace:${a.workspaceId}`);
    await page.getByRole('link', { name: 'Audit log', exact: true }).click();
    expect((await workspaceRead).status()).toBe(200);
    await expect(page.getByTestId('workspace-audit-log')).toBeVisible();
    const workspaceVersions = readFromUI(page, `workspace:${a.workspaceId}`,
      params => params.get('action') === 'dataset.version_saved');
    await panel.getByRole('combobox', { name: 'Action', exact: true }).click();
    await page.getByRole('option', { name: 'Versions (51)', exact: true }).click();
    const workspaceResponse = await workspaceVersions;
    expect(workspaceResponse.status()).toBe(200);
    expect((await workspaceResponse.json() as AuditPage).entries).toEqual(expectedVersions.slice(0, 50));
    await expectEntries(panel, expectedVersions.slice(0, 50), 51);
    await expect(panel).not.toContainText(foreign.name);
  } finally { await context.close(); }

  const otherContext = await scopes.openContext(browser, b);
  await otherContext.route('**/*', route => ['localhost', '127.0.0.1'].includes(new URL(route.request().url()).hostname)
    ? route.continue() : route.abort('blockedbyclient'));
  try {
    const page = await otherContext.newPage();
    page.setDefaultTimeout(60_000);
    const ownRead = await openFromList(page, foreign);
    expect(ownRead.total).toBe(1);
    expect(ownRead.entries[0]).toMatchObject({ action: 'dataset.version_saved',
      scope: { id: foreign.id, name: foreign.name }, actor: { id: b.userId },
      summary: saved.find(version => version.dataset === foreign.id)!.description });
    await expectEntries(page.getByTestId('audit-drawer'), ownRead.entries, 1);
    await expect(page.getByTestId('audit-drawer')).not.toContainText(own.name);
  } finally { await otherContext.close(); }

  for (const scope of [`dataset:${own.id}`, `workspace:${a.workspaceId}`]) {
    const denied = await scopes.send<{ status: boolean; code: string }>(b, 'GET', AUDIT, undefined, { scope });
    expect(denied.status).toBe(404);
    expect(denied.body).toMatchObject({ status: false, code: 'not_found' });
    expect(JSON.stringify(denied.body)).not.toContain(own.name);
  }
  expect((await scopes.send(scopes.viewer, 'GET', AUDIT, undefined,
    { scope: `workspace:${a.workspaceId}` })).status).toBe(403);
  expect((await scopes.send(scopes.withWorkspace(a, scopes.emptyWorkspace.id), 'GET', AUDIT, undefined,
    { scope: `dataset:${own.id}` })).status).toBe(404);
  for (const method of ['POST', 'PUT', 'PATCH', 'DELETE'])
    expect((await scopes.send(b, method, AUDIT, { scope: `dataset:${own.id}` })).status).toBe(405);
  expect((await scopes.send(b, 'POST', versions(own.id), {
    items: [], description: `${prefix}-refused`,
  })).status).toBe(404);
  const foreignWorkspace = await b.api.get<AuditPage>(AUDIT, {
    scope: `workspace:${b.workspaceId}`, action: 'dataset.version_saved', page_size: 200,
  });
  expect(foreignWorkspace.total).toBe(1);
  expect(foreignWorkspace.entries.map(entry => entry.scope.id)).toEqual([foreign.id]);
  expect(await storage()).toEqual(before);
  expect((await a.api.get<AuditPage>(AUDIT, { scope: `dataset:${own.id}`, page_size: 200 })).entries)
    .toEqual(complete.entries);
});
