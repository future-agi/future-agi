import type { Page, Request, Response } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// Draft: not browser-executed; managed execution and one-sided fallibility proofs are owed.
// e2e/README.md, Writing a flow: per-action first-paint budget, not CDC (these reads use PG).
const UI_READY = 60_000;
// A step chains navigation and several UI_READY waits; its own ceiling must
// outlast them, or the step deadline fires before any single wait can.
const STEP_READY = 3 * UI_READY;
// futureagi/model_hub/serializers/manual_dataset.py; views/datasets/create/blank_grid.py.
const CREATE = '/model-hub/develops/create-dataset-manually/';
// futureagi/model_hub/views/dataset_versions.py and serializers/dataset_version_table.py.
const versionsPath = (id: string) => `/model-hub/datasets/${id}/versions/`;
const livePath = (id: string) => `/model-hub/develops/${id}/get-dataset-table/`;
const tablePath = (dataset: string, version: string) => `${versionsPath(dataset)}${version}/table/`;
// frontend/src/sections/develop-detail/DataTab/Versions/versionText.js:restoreItems.
const RESTORE_SUMMARY = '1 edited row goes back to its old values';

// Exact row-operation envelopes: serializers/dataset_versions.py (not the explicit-items branch).
type Version = {
  id: string; dataset: string; parent_version: string | null; number: number;
  organization: string; workspace: string; created_by: { id: string; name: string };
  description: string; tags: string[]; row_count: number; is_latest: boolean; content_hash: string;
};
type SavedResponse = { status: boolean; result: { version: Version; row_id_map: Record<string, string> } };
type VersionPage = { status: boolean; result: {
  dataset_id: string; versions: Version[]; limit: number; offset: number; has_more: boolean;
} };
type Item = { id: string; legacy_row: string; input: { values: Record<string, string> }; content_hash: string };
type Detail = { status: boolean; result: { version: Version; items: Item[]; has_more: boolean } };
// services/dataset_table_format.py:format_table_row and dataset_version_table.py:build_version_table.
type Table = { status: boolean; result: {
  table: (Record<string, unknown> & { row_id: string; version_item_id?: string })[];
  column_config: { id: string; name: string }[];
  metadata: { as_of: { number: number; latest_number: number }; total_rows: number };
} };
type Changes = { status: boolean; result: {
  from: number; to: number; counts: { added: number; modified: number; deleted: number;
    split_changes: number; status_changes: number };
  rows: { row_id: string; cells: Record<string, { column_name: string; before: string; after: string }> }[];
  has_more: boolean;
} };
type Seed = { id: string; name: string; row: string; column: string };
type Snapshot = { seed: Seed; actor: ScopeActor; version: Version; value: string };
type StoredVersion = {
  id: string; dataset_id: string; parent_version_id: string | null; organization_id: string;
  workspace_id: string; created_by_id: string; description: string; metadata: unknown;
  content_hash: string; deleted: boolean;
};
type StoredItem = { id: string; dataset_version_id: string; legacy_row_id: string;
  input: { values: Record<string, string> }; metadata: unknown; content_hash: string; deleted: boolean };

function responseFor(page: Page, path: string, method = 'GET',
  params: (query: URLSearchParams) => boolean = () => true) {
  return page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === path && response.request().method() === method && params(url.searchParams);
  }, { timeout: UI_READY });
}

function expectTable(body: Table, seed: Seed, value: string, historical?: Version, latest?: Version) {
  expect(body.status).toBe(true);
  expect(body.result.table.map(row => row.row_id)).toEqual([seed.row]);
  expect(body.result.column_config.map(column => ({ id: column.id, name: column.name })))
    .toEqual([{ id: seed.column, name: 'input' }]);
  expect((body.result.table[0][seed.column] as { cell_value: string }).cell_value).toBe(value);
  expect(body.result.metadata.total_rows).toBe(1);
  if (historical) {
    expect(body.result.metadata.as_of).toMatchObject({ number: historical.number, latest_number: latest!.number });
    expect(body.result.table[0].version_item_id).toEqual(expect.any(String));
  }
}

// lib/scope-actors.ts: digest attachments omit emails; our custom attachments hold IDs only.
test.use({ scopeEvidence: 'digest' });

test('Save dataset edits, reopen frozen history and restore earlier values without exposing another organization.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-GRID-11', area: 'dsx-walks',
    userGoal: 'Save pending dataset edits as a version, reopen its frozen values, restore those values as a new latest version, and keep another organization’s data inaccessible.',
    steps: [
      'seed one-row datasets and baseline versions in two organizations through public APIs',
      'open the owned dataset, stage a cell edit, review it and save a described and tagged version',
      'append 100 successor snapshots through the API, with a divergent final value',
      'filter complete paginated history, reopen the saved snapshot, reload and verify read-only values',
      'restore through the banner and confirmation dialog, then reload the new latest version',
      'retain unavailable historical intent and refuse foreign organization, workspace and restore-source requests',
    ],
    backendChecks: [
      'Pending edits leave the exact API version set and Postgres cells and snapshots unchanged until Save version succeeds.',
      'Save creates one tenant-scoped child snapshot with the exact value, description and tag in API and Postgres.',
      'Paginated history returns the exact full version-ID set and the saved table remains frozen after later writes and reload.',
      'Restore appends a latest snapshot with the saved value while preserving all earlier snapshot contents.',
      'An unavailable historical URL is retained without a live-table response or editable live grid.',
      'Foreign organization, workspace and restore-source requests return 404 with both tenants’ API and Postgres state unchanged.',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  // 300 s setup + 12 short UI steps * 60 s + 120 s verification + 60 s headroom.
  test.setTimeout(1_200_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  const prefix = `e2e-versions-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const baselineValue = `${prefix}-baseline`, savedValue = `${prefix}-saved`;
  const laterValue = `${prefix}-later`, foreignValue = `${prefix}-foreign`;
  const description = `${prefix}-reviewed`, tag = `saved-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const snapshots: Snapshot[] = [];
  const seeds: Seed[] = [];

  const recordVersion = async (actor: ScopeActor, seed: Seed, version: Version, value: string,
    parent: Version | null, note: string, tags: string[] = []) => {
    expect(version).toMatchObject({ dataset: seed.id, parent_version: parent?.id ?? null,
      number: parent ? parent.number + 1 : 1, organization: actor.organizationId,
      workspace: actor.workspaceId, created_by: { id: actor.userId }, description: note,
      tags, row_count: 1, is_latest: true });
    snapshots.push({ seed, actor, version, value });
    await testInfo.attach(`version-${snapshots.length}`, { contentType: 'application/json',
      body: JSON.stringify({ datasetId: seed.id, versionId: version.id, parentId: version.parent_version }) });
  };
  // serializers/dataset_version_operations.py: update_cell row/column/value; base is server-checked.
  const operation = (seed: Seed, value: string) => ({ op: 'update_cell', row_id: seed.row,
    column_id: seed.column, value });
  const save = async (actor: ScopeActor, seed: Seed, parent: Version | null, value: string,
    note: string, edit: boolean) => {
    const operations = edit ? [operation(seed, value)] : [];
    const response = await scopes.send<SavedResponse>(actor, 'POST', versionsPath(seed.id), {
      base_version_id: parent?.id ?? null, description: note, operations,
    });
    if (response.status !== 201) {
      // Value-free: the server's refusal text and the request's shape, never cell values or notes.
      const body = response.body as unknown as Record<string, unknown> | null;
      const result = body?.result;
      await testInfo.attach(`diag-grid11-save-${snapshots.length + 1}`, { contentType: 'application/json',
        body: JSON.stringify({
          status: response.status,
          bodyKeys: body ? Object.keys(body) : null,
          message: typeof result === 'string' ? result.slice(0, 300) : null,
          resultKeys: result && typeof result === 'object' ? Object.keys(result as object) : null,
          errors: body && typeof body.errors === 'object' ? Object.keys(body.errors as object) : null,
          base: parent ? 'set' : 'null', parentNumber: parent?.number ?? null,
          operations: operations.map(op => ({ op: op.op, row: Boolean(op.row_id), column: Boolean(op.column_id) })),
          seed: { row: Boolean(seed.row), column: Boolean(seed.column) },
          actorIsOwnerA: actor === scopes.ownerA, snapshotsSoFar: snapshots.length,
        }) });
    }
    expect(response.status).toBe(201);
    expect(response.body.status).toBe(true);
    expect(response.body.result.row_id_map).toEqual({});
    const version = response.body.result.version;
    await recordVersion(actor, seed, version, value, parent, note);
    return version;
  };

  await test.step('Create owned datasets and baseline snapshots', async () => {
    for (const [actor, suffix, value] of [[a, 'a', baselineValue], [b, 'b', foreignValue]] as const) {
      const name = `${prefix}-${suffix}`;
      const created = await scopes.send<{ status: boolean; result: { dataset_id: string } }>(actor, 'POST', CREATE, {
        dataset_name: name, number_of_rows: 1, number_of_columns: 1,
        columns: [{ name: 'input', type: 'text', role: 'input' }],
      });
      expect(created.status).toBe(200);
      expect(created.body.status).toBe(true);
      const id = created.body.result.dataset_id;
      await testInfo.attach(`dataset-${suffix}`, { contentType: 'application/json', body: JSON.stringify({
        datasetId: id, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      }) });
      const table = await actor.api.get<Table>(livePath(id));
      expect(table.result.table).toHaveLength(1);
      expect(table.result.column_config).toHaveLength(1);
      const seed = { id, name, row: table.result.table[0].row_id, column: table.result.column_config[0].id };
      seeds.push(seed);
      await testInfo.attach(`row-${suffix}`, { contentType: 'application/json',
        body: JSON.stringify({ datasetId: id, rowId: seed.row, columnId: seed.column }) });
      await save(actor, seed, null, value, `${name}-baseline`, true);
    }
  }, { timeout: 60_000 });
  const [own, foreign] = seeds;
  const baseline = snapshots[0].version, foreignVersion = snapshots[1].version;

  // models/dataset_versions.py, models/develop_dataset.py; save.py:844 stores input.values.
  // Ordered, parameterized PG reads also retain hashes/metadata to detect any historical mutation.
  const storage = async () => ({
    datasets: await probe.pg<{ id: string; name: string; organization_id: string; workspace_id: string; deleted: boolean }>(
      `SELECT id, name, organization_id, workspace_id, deleted FROM model_hub_dataset
       WHERE id=ANY($1::uuid[]) ORDER BY id`, [seeds.map(seed => seed.id)]),
    versions: await probe.pg<StoredVersion>(
      `SELECT id, dataset_id, parent_version_id, organization_id, workspace_id, created_by_id,
       description, metadata, content_hash, deleted FROM model_hub_dataset_version
       WHERE dataset_id=ANY($1::uuid[]) ORDER BY dataset_id, created_at, id`, [seeds.map(seed => seed.id)]),
    items: await probe.pg<StoredItem>(
      `SELECT i.id, i.dataset_version_id, i.legacy_row_id, i.input, i.metadata, i.content_hash, i.deleted
       FROM model_hub_dataset_version_item i JOIN model_hub_dataset_version v ON v.id=i.dataset_version_id
       WHERE v.dataset_id=ANY($1::uuid[]) ORDER BY i.dataset_version_id, i.id`, [seeds.map(seed => seed.id)]),
    cells: await probe.pg<{ id: string; dataset_id: string; row_id: string; column_id: string; value: string; deleted: boolean }>(
      `SELECT id, dataset_id, row_id, column_id, value, deleted FROM model_hub_cell
       WHERE dataset_id=ANY($1::uuid[]) ORDER BY dataset_id, row_id, column_id, id`, [seeds.map(seed => seed.id)]),
    tags: await probe.pg<{ dataset_id: string; version_id: string; name: string }>(
      `SELECT dataset_id, version_id, name FROM model_hub_datasetversiontag
       WHERE dataset_id=ANY($1::uuid[]) ORDER BY dataset_id, name`, [seeds.map(seed => seed.id)]),
  });
  const expectStorage = async (ownValue: string, saved?: Version) => {
    const state = await storage();
    expect(state.datasets).toHaveLength(2);
    for (const [actor, seed, value] of [[a, own, ownValue], [b, foreign, foreignValue]] as const) {
      expect(state.datasets.find(row => row.id === seed.id)).toEqual({ id: seed.id, name: seed.name,
        organization_id: actor.organizationId, workspace_id: actor.workspaceId, deleted: false });
      expect(state.cells.filter(row => row.dataset_id === seed.id)).toEqual([{
        id: expect.any(String), dataset_id: seed.id, row_id: seed.row, column_id: seed.column, value, deleted: false,
      }]);
    }
    expect(state.versions.map(row => row.id).sort()).toEqual(snapshots.map(row => row.version.id).sort());
    expect(state.items).toHaveLength(snapshots.length);
    for (const { actor, seed, version, value } of snapshots) {
      expect(state.versions.find(row => row.id === version.id)).toMatchObject({
        dataset_id: seed.id, parent_version_id: version.parent_version, organization_id: actor.organizationId,
        workspace_id: actor.workspaceId, created_by_id: actor.userId, description: version.description,
        content_hash: version.content_hash, deleted: false,
      });
      expect(state.items.filter(row => row.dataset_version_id === version.id)).toEqual([{
        id: expect.any(String), dataset_version_id: version.id, legacy_row_id: seed.row,
        input: { values: { [seed.column]: value } }, metadata: expect.any(Object),
        content_hash: expect.any(String), deleted: false,
      }]);
    }
    expect(state.tags).toEqual(saved ? [{ dataset_id: own.id, version_id: saved.id, name: tag }] : []);
    return state;
  };
  const listAll = async (actor: ScopeActor, seed: Seed) => {
    const all: Version[] = [];
    let offset = 0;
    for (;;) {
      const response = await scopes.send<VersionPage>(actor, 'GET', versionsPath(seed.id), undefined, { limit: 100, offset });
      expect(response.status).toBe(200);
      expect(response.body.status).toBe(true);
      const result = response.body.result;
      expect(result).toMatchObject({ dataset_id: seed.id, limit: 100, offset });
      all.push(...result.versions);
      if (!result.has_more) break;
      expect(result.versions).toHaveLength(result.limit);
      offset += result.limit;
      expect(offset).toBeLessThanOrEqual(200);
    }
    expect(all.map(version => version.id)).toEqual(snapshots.filter(row => row.seed.id === seed.id)
      .map(row => row.version.id).reverse());
    expect(all.filter(version => version.is_latest).map(version => version.id)).toEqual([all[0].id]);
    return all;
  };
  const expectSnapshot = async (actor: ScopeActor, seed: Seed, version: Version, value: string, latest: Version) => {
    const detail = await actor.api.get<Detail>(`${versionsPath(seed.id)}${version.id}/`);
    expect(detail.status).toBe(true);
    expect(detail.result.version).toMatchObject({ id: version.id, dataset: seed.id,
      organization: actor.organizationId, workspace: actor.workspaceId, description: version.description });
    expect(detail.result.has_more).toBe(false);
    expect(detail.result.items).toHaveLength(1);
    expect(detail.result.items[0]).toMatchObject({ legacy_row: seed.row, input: { values: { [seed.column]: value } } });
    const table = await actor.api.get<Table>(tablePath(seed.id, version.id), { page_size: 30, current_page_index: 0 });
    expectTable(table, seed, value, version, latest);
    expect(table.result.table[0].version_item_id).toBe(detail.result.items[0].id);
    return { detail, table };
  };
  const initialStorage = await expectStorage(baselineValue);
  const initialList = await listAll(a, own);
  await expectSnapshot(b, foreign, foreignVersion, foreignValue, foreignVersion);

  const context = await scopes.openContext(browser, a, {
    options: { viewport: { width: 1600, height: 1000 } },
    guard: async ctx => {
      await ctx.route('**/*', route => {
        const url = new URL(route.request().url());
        return ['localhost', '127.0.0.1'].includes(url.hostname) || ['data:', 'blob:'].includes(url.protocol)
          ? route.continue() : route.abort('blockedbyclient');
      });
    },
  });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    const cell = page.locator(`.ag-row[row-id="${own.row}"] [col-id="${own.column}"]`);
    const pending = page.getByRole('status', { name: 'Unsaved changes', exact: true });
    const chip = (number: number) => page.getByRole('button', { name: `Dataset version v${number}`, exact: true });
    const mutations: string[] = [];
    const mutationRequests: Request[] = [];
    // develop_dataset.py GetRowDataView reads a row and takes its filters as a POST body
    // (dataset_permissions.py READ_ACTIONS); that exact read is not a write.
    const readsSentAsPost = new Set([`/model-hub/develops/${own.id}/get-row-data/`]);
    page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (request.method() === 'POST' && readsSentAsPost.has(path)) return;
      if (!['GET', 'HEAD', 'OPTIONS'].includes(request.method()) &&
        (path.startsWith(`/model-hub/develops/${own.id}/`) || path.startsWith(versionsPath(own.id)))) {
        mutations.push(`${request.method()} ${path}`);
        mutationRequests.push(request);
      }
    });
    // Value-free diagnosis of unexpected writes: method, path with ids masked, status. No bodies.
    const attachMutations = async (name: string, from: number) => {
      const masked = (path: string) =>
        path.replace(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi, '<id>');
      const entries = await Promise.all(mutationRequests.slice(from).map(async request => ({
        method: request.method(),
        path: masked(new URL(request.url()).pathname),
        status: (await request.response().catch(() => null))?.status() ?? null,
      })));
      await testInfo.attach(name, { contentType: 'application/json', body: JSON.stringify(entries) });
    };
    // Value-free diagnosis: the versions list read the version chip depends on.
    const versionsStatus: number[] = [];
    page.on('response', response => {
      if (new URL(response.url()).pathname === versionsPath(own.id) && response.request().method() === 'GET')
        versionsStatus.push(response.status());
    });

    await test.step('Open the dataset through its real landing list', async () => {
      await page.goto('/dashboard/develop', { waitUntil: 'domcontentloaded' });
      await page.getByRole('textbox', { name: 'Search datasets', exact: true }).fill(own.name);
      await page.getByRole('grid', { name: 'Datasets', exact: true })
        .getByRole('link', { name: own.name, exact: true }).click();
      await expect(page).toHaveURL(url => url.pathname === `/dashboard/develop/${own.id}`, { timeout: UI_READY });
      try {
        // A hidden/unclaimed surface is an explicit failure, never a skip or a runtime override.
        await expect(chip(baseline.number), 'Dataset version controls must be available on the candidate')
          .toBeVisible({ timeout: UI_READY });
      } catch (error) {
        // ARIA names and counts only: nothing inside the grid, no cell values.
        const diag = await page.evaluate(() => {
          const vis = (e: Element) => !!(e as HTMLElement).offsetParent || e.getClientRects().length > 0;
          const outsideGrid = (e: Element) => !e.closest('.ag-root, .ag-popup-editor');
          const name = (e: Element) => e.getAttribute('aria-label')
            ?? (e.getAttribute('aria-labelledby') ? '[labelledby]' : null);
          const pick = (sel: string) => [...document.querySelectorAll(sel)]
            .filter(e => vis(e) && outsideGrid(e)).map(name).filter(Boolean);
          const chips = [...document.querySelectorAll('[data-testid="dataset-version-chip"]')];
          return {
            path: location.pathname,
            search: location.search,
            buttons: pick('button,[role="button"]'),
            comboboxes: pick('[role="combobox"]'),
            tabs: [...document.querySelectorAll('[role="tab"]')].filter(vis)
              .map(e => e.getAttribute('aria-label') ?? e.textContent?.trim().slice(0, 40)),
            statusAlertDialog: [...document.querySelectorAll('[role="status"],[role="alert"],[role="dialog"]')]
              .filter(vis).map(e => `${e.getAttribute('role')}:${e.getAttribute('aria-label') ?? ''}`),
            chipCount: chips.length,
            chipLabelledBy: chips.map(c => c.hasAttribute('aria-labelledby')),
            chipAriaHiddenAncestor: chips.map(c => !!c.closest('[aria-hidden="true"]')),
            rootAriaHidden: document.getElementById('root')?.getAttribute('aria-hidden') ?? null,
          };
        });
        await testInfo.attach('diag-grid11-versions', { contentType: 'application/json',
          body: JSON.stringify({ ...diag, versionsStatus }) });
        throw error;
      }
      await expect(cell).toHaveText(baselineValue, { timeout: UI_READY });
    }, { timeout: STEP_READY });

    await test.step('Stage a text edit without persisting it', async () => {
      const beforeMutations = mutations.length;
      // common.js: text uses agLargeTextCellEditor in a popup (popupParent = body). Enter commits it
      // (Shift+Enter is a new line); focus() elsewhere never stops it, because AG Grid's focus-loss
      // listener sits on the grid viewports and the popup is outside them.
      await cell.dblclick();
      const editor = page.locator('.ag-popup-editor').getByRole('textbox');
      await expect(editor).toBeVisible({ timeout: UI_READY });
      await editor.fill(savedValue);
      await editor.press('Enter');
      try {
        await expect(editor).toHaveCount(0, { timeout: UI_READY });
      } catch (error) {
        // Editing state and focus only; no cell values.
        const diag = await page.evaluate(() => {
          const a = document.activeElement as HTMLElement | null;
          return {
            popupEditors: document.querySelectorAll('.ag-popup-editor').length,
            active: a ? { tag: a.tagName, role: a.getAttribute('role'), aria: a.getAttribute('aria-label'),
              inPopup: !!a.closest('.ag-popup-editor'), inGrid: !!a.closest('.ag-root') } : null,
            inlineEditing: document.querySelectorAll('.ag-cell-inline-editing').length,
            popupEditing: document.querySelectorAll('.ag-cell-popup-editing').length,
          };
        });
        await testInfo.attach('diag-grid11-stage-edit', { contentType: 'application/json', body: JSON.stringify(diag) });
        throw error;
      }
      await expect(pending).toBeVisible({ timeout: UI_READY });
      await expect(cell).toHaveText(savedValue, { timeout: UI_READY });
      await expect(pending.getByRole('button', { name: 'Review & save version', exact: true }))
        .toBeVisible({ timeout: UI_READY });
      expectTable(await a.api.get<Table>(livePath(own.id)), own, baselineValue);
      expect(await listAll(a, own)).toEqual(initialList);
      expect(await storage()).toEqual(initialStorage);
      expect(mutations.slice(beforeMutations)).toEqual([]);
    }, { timeout: STEP_READY });

    await test.step('Review the staged value and describe the version', async () => {
      await pending.getByRole('button', { name: 'Review & save version', exact: true }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog.getByText(savedValue, { exact: true })).toBeVisible({ timeout: UI_READY });
      await dialog.getByRole('textbox', { name: 'Description', exact: true }).fill(description);
      await dialog.getByRole('combobox', { name: 'Tag', exact: true }).fill(tag);
      await dialog.getByRole('textbox', { name: 'Description', exact: true }).focus();
    }, { timeout: STEP_READY });

    let saved!: Version;
    await test.step('Save exactly one described and tagged child snapshot', async () => {
      const response = responseFor(page, versionsPath(own.id), 'POST');
      await page.getByTestId('save-version-submit').click();
      const actual = await response;
      expect(actual.request().postDataJSON()).toEqual({ base_version_id: baseline.id, description, tag,
        operations: [operation(own, savedValue)] });
      expect(actual.status()).toBe(201);
      const body = await actual.json() as SavedResponse;
      expect(body.status).toBe(true);
      expect(body.result.row_id_map).toEqual({});
      saved = body.result.version;
      await recordVersion(a, own, saved, savedValue, baseline, description, [tag]);
      await expect(pending).toHaveCount(0, { timeout: UI_READY });
      await expect(chip(saved.number)).toBeVisible({ timeout: UI_READY });
      await expect(cell).toHaveText(savedValue, { timeout: UI_READY });
      expectTable(await a.api.get<Table>(livePath(own.id)), own, savedValue);
      await expectStorage(savedValue, saved);
      await listAll(a, own);
      await expectSnapshot(a, own, saved, savedValue, saved);
    }, { timeout: STEP_READY });

    let latest = saved;
    await test.step('Append a long history ending in a different value', async () => {
      // dataset_version_save.py refuses a save that changes nothing ("There are no changes to
      // save."), so every successor makes a real edit; the last one ends on laterValue.
      for (let index = 0; index < 100; index++) {
        latest = await save(a, own, latest, index === 99 ? laterValue : `${prefix}-step-${index + 1}`,
          `${prefix}-successor-${index + 1}`, true);
      }
      const all = await listAll(a, own);
      expect(all).toHaveLength(102);
      expect(all.slice(0, 100).map(version => version.id)).not.toContain(saved.id);
      expect(all[100].id).toBe(saved.id);
      expectTable(await a.api.get<Table>(livePath(own.id)), own, laterValue);
      await expectStorage(laterValue, saved);
      await expectSnapshot(a, own, saved, savedValue, latest);
    }, { timeout: 240_000 });

    await test.step('Load complete history beyond the first list page', async () => {
      const secondPage = responseFor(page, versionsPath(own.id), 'GET', query => query.get('offset') === '100');
      await page.reload({ waitUntil: 'domcontentloaded' });
      expect((await secondPage).status()).toBe(200);
      await expect(chip(latest.number)).toBeVisible({ timeout: UI_READY });
      await expect(cell).toHaveText(laterValue, { timeout: UI_READY });
      await chip(latest.number).click();
      // MenuItems.jsx renders the row's key cap ("H") inside the menuitem, so its accessible name is
      // the label plus the cap; versionChipMenu.js gives the row data-menu-item="history". History
      // must still be closed after the reload: the row reads "Version history", not "Hide version history".
      const historyItem = page.locator('[role="menuitem"][data-menu-item="history"]');
      try {
        await expect(historyItem).toHaveText(/^Version history\s*H?$/, { timeout: UI_READY });
      } catch (error) {
        // The chip menu's row ids and labels only (version numbers and seeded tags), no cell values.
        const diag = await page.evaluate(() => [...document.querySelectorAll('[role^="menuitem"]')]
          .map(e => ({ id: e.getAttribute('data-menu-item'), role: e.getAttribute('role'),
            text: (e.textContent ?? '').trim().slice(0, 60) })));
        await testInfo.attach('diag-grid11-history-menu', { contentType: 'application/json', body: JSON.stringify(diag) });
        throw error;
      }
      await historyItem.click();
      const history = page.getByRole('complementary', { name: 'Version history', exact: true });
      await expect(history.getByText(`102 versions · v${latest.number} is latest`, { exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await expect(history.getByRole('button', { name: /^Version \d+$/ })).toHaveCount(102, { timeout: UI_READY });
      await history.getByRole('textbox', { name: 'Filter versions', exact: true }).fill(description);
      await expect(history.getByRole('button', { name: /^Version \d+$/ })).toHaveCount(1, { timeout: UI_READY });
      await expect(history.getByRole('button', { name: `Version ${saved.number}`, exact: true }))
        .toBeVisible({ timeout: UI_READY });
    }, { timeout: STEP_READY });

    // AsOfBanner.jsx's region label and exact Read-only copy; useVersionUrl.js's numeric version query.
    const assertFrozen = async (response: Response) => {
      expect(response.status()).toBe(200);
      expect(new URL(response.url()).pathname).toBe(tablePath(own.id, saved.id));
      expectTable(await response.json() as Table, own, savedValue, saved, latest);
      await expect(page).toHaveURL(url => url.searchParams.get('version') === String(saved.number), { timeout: UI_READY });
      await expect(page.getByRole('region', { name: `Viewing v${saved.number}`, exact: true })
        .getByText('Read-only', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(cell).toHaveText(savedValue, { timeout: UI_READY });
    };
    await test.step('Open the saved frozen version from the filtered history', async () => {
      const response = responseFor(page, tablePath(own.id, saved.id));
      await page.getByRole('complementary', { name: 'Version history', exact: true })
        .getByRole('button', { name: `Version ${saved.number}`, exact: true }).click();
      await assertFrozen(await response);
      await page.getByRole('button', { name: 'Close version history', exact: true }).click();
    }, { timeout: STEP_READY });

    let changesResponse!: Response;
    await test.step('Reload frozen history and refuse normal cell editing', async () => {
      const response = responseFor(page, tablePath(own.id, saved.id));
      // AsOfBanner and RestoreVersionDialog share this real comparison query/cache.
      const changes = responseFor(page, `${versionsPath(own.id)}${saved.id}/changes/`, 'GET',
        query => query.get('against') === 'latest');
      await page.reload({ waitUntil: 'domcontentloaded' });
      await assertFrozen(await response);
      changesResponse = await changes;
      const beforeMutations = mutations.length;
      await cell.dblclick();
      await page.keyboard.press('Enter');
      await expect(page.locator('.ag-popup-editor')).toHaveCount(0, { timeout: UI_READY });
      await expect(pending).toHaveCount(0, { timeout: UI_READY });
      await expect(cell).toHaveText(savedValue, { timeout: UI_READY });
      await expectSnapshot(a, own, saved, savedValue, latest);
      expectTable(await a.api.get<Table>(livePath(own.id)), own, laterValue);
      if (mutations.length > beforeMutations) await attachMutations('diag-grid11-frozen-edit', beforeMutations);
      expect(mutations.slice(beforeMutations)).toEqual([]);
    }, { timeout: STEP_READY });

    const beforeRestore = await storage();
    await test.step('Inspect the restoration summary against the latest values', async () => {
      expect(changesResponse.status()).toBe(200);
      const changes = await changesResponse.json() as Changes;
      expect(changes.status).toBe(true);
      expect(changes.result).toMatchObject({ from: saved.number, to: latest.number, has_more: false,
        counts: { added: 0, modified: 1, deleted: 0, split_changes: 0, status_changes: 0 } });
      expect(changes.result.rows.map(row => ({ row_id: row.row_id, cells: row.cells }))).toEqual([{
        row_id: own.row, cells: { [own.column]: { column_name: 'input', before: savedValue, after: laterValue } },
      }]);
      await page.getByRole('region', { name: `Viewing v${saved.number}`, exact: true })
        .getByRole('button', { name: `Restore as v${latest.number + 1}…`, exact: true }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog.getByText(`Restore v${saved.number} as v${latest.number + 1}?`, { exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await expect(dialog.getByText(RESTORE_SUMMARY, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: STEP_READY });

    let restored!: Version;
    await test.step('Restore as a new latest snapshot without altering history', async () => {
      const response = responseFor(page, versionsPath(own.id), 'POST');
      await page.getByRole('dialog').getByRole('button', { name: `Restore as v${latest.number + 1}`, exact: true }).click();
      const actual = await response;
      expect(actual.request().postDataJSON()).toEqual({ base_version_id: latest.id,
        restore_from: saved.id, description: `Restored v${saved.number}` });
      expect(actual.status()).toBe(201);
      const body = await actual.json() as SavedResponse;
      expect(body.status).toBe(true);
      expect(body.result.row_id_map).toEqual({});
      restored = body.result.version;
      await recordVersion(a, own, restored, savedValue, latest, `Restored v${saved.number}`);
      await expect(page).toHaveURL(url => !url.searchParams.has('version'), { timeout: UI_READY });
      await expect(chip(restored.number)).toBeVisible({ timeout: UI_READY });
      await expect(cell).toHaveText(savedValue, { timeout: UI_READY });
      const afterRestore = await expectStorage(savedValue, saved);
      expect(afterRestore.versions.filter(version => version.id !== restored.id)).toEqual(beforeRestore.versions);
      expect(afterRestore.items.filter(item => item.dataset_version_id !== restored.id)).toEqual(beforeRestore.items);
      await listAll(a, own);
      await expectSnapshot(a, own, saved, savedValue, restored);
      await expectSnapshot(a, own, latest, laterValue, restored);
    }, { timeout: STEP_READY });

    await test.step('Reload the restored latest grid', async () => {
      const response = responseFor(page, livePath(own.id));
      await page.reload({ waitUntil: 'domcontentloaded' });
      const actual = await response;
      expect(actual.status()).toBe(200);
      expectTable(await actual.json() as Table, own, savedValue);
      await expect(page).toHaveURL(url => !url.searchParams.has('version'), { timeout: UI_READY });
      await expect(chip(restored.number)).toBeVisible({ timeout: UI_READY });
      await expect(cell).toHaveText(savedValue, { timeout: UI_READY });
      await expect(page.getByTestId('as-of-banner')).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: STEP_READY });

    await test.step('Keep an unavailable historical link out of the live grid', async () => {
      const unavailable = restored.number + 1000;
      // A live row read would put live rows under a historical link. DatasetNotFound.jsx's
      // existence probe reads the same path with column_config_only=true, which returns no rows.
      const liveRowReads: number[] = [];
      const liveReads: { status: number; keys: string[]; pageSize: string | null }[] = [];
      const observeLive = (response: Response) => {
        const url = new URL(response.url());
        if (url.pathname !== livePath(own.id)) return;
        // page_size tells the readers apart (the grid pages 30, the sample line 200).
        liveReads.push({ status: response.status(), keys: [...url.searchParams.keys()].sort(),
          pageSize: url.searchParams.get('page_size') });
        if (url.searchParams.get('column_config_only') !== 'true') liveRowReads.push(response.status());
      };
      page.on('response', observeLive);
      try {
        await page.goto(`/dashboard/develop/${own.id}?tab=data&version=${unavailable}`, { waitUntil: 'domcontentloaded' });
        // AsOfBanner.jsx:165-176 retains the region and gives the unavailable text role=status.
        await expect(page.getByRole('region', { name: `Viewing v${unavailable}`, exact: true })
          .getByRole('status')).toHaveText(
          `Version v${unavailable} is unavailable. Retry or go back to latest.`, { timeout: UI_READY });
        await expect(page).toHaveURL(url => url.searchParams.get('version') === String(unavailable), { timeout: UI_READY });
        await expect(cell).toHaveCount(0, { timeout: UI_READY });
        await expect(page.locator('.ag-popup-editor')).toHaveCount(0, { timeout: UI_READY });
        await expect(pending).toHaveCount(0, { timeout: UI_READY });
        // Query parameter names, statuses and page_size only, no other values.
        if (liveReads.length) {
          await testInfo.attach('diag-grid11-unavailable', { contentType: 'application/json',
            body: JSON.stringify(liveReads) });
        }
        expect(liveRowReads).toEqual([]);
      } finally { page.off('response', observeLive); }
    }, { timeout: STEP_READY });

    await test.step('Refuse foreign scopes and restore sources without changing either tenant', async () => {
      const before = await storage();
      const ownList = await listAll(a, own), foreignList = await listAll(b, foreign);
      const ownRead = await expectSnapshot(a, own, restored, savedValue, restored);
      const foreignRead = await expectSnapshot(b, foreign, foreignVersion, foreignValue, foreignVersion);
      const detail = `${versionsPath(own.id)}${saved.id}/`;
      for (const outsider of [b, scopes.withWorkspace(a, scopes.emptyWorkspace.id)]) {
        for (const path of [versionsPath(own.id), detail, tablePath(own.id, saved.id), `${detail}changes/`]) {
          const denied = await scopes.send(outsider, 'GET', path);
          expect(denied.status, `GET ${path} must refuse this scope`).toBe(404);
        }
        expect((await scopes.send(outsider, 'POST', versionsPath(own.id), {
          base_version_id: restored.id, description: `${prefix}-refused-save`,
          operations: [operation(own, `${prefix}-refused-value`)],
        })).status).toBe(404);
        expect((await scopes.send(outsider, 'POST', versionsPath(own.id), {
          base_version_id: restored.id, restore_from: saved.id, description: `${prefix}-refused-restore`,
        })).status).toBe(404);
        expect((await scopes.send(outsider, 'PATCH', detail, {
          description: `${prefix}-refused-description`, tag: 'refused-tag',
        })).status).toBe(404);
      }
      expect((await scopes.send(a, 'POST', versionsPath(own.id), {
        base_version_id: restored.id, restore_from: foreignVersion.id, description: `${prefix}-refused-source`,
      })).status).toBe(404);
      expect(await storage()).toEqual(before);
      expect(await listAll(a, own)).toEqual(ownList);
      expect(await listAll(b, foreign)).toEqual(foreignList);
      expect(await expectSnapshot(a, own, restored, savedValue, restored)).toEqual(ownRead);
      expect(await expectSnapshot(b, foreign, foreignVersion, foreignValue, foreignVersion)).toEqual(foreignRead);
      expectTable(await a.api.get<Table>(livePath(own.id)), own, savedValue);
      expectTable(await b.api.get<Table>(livePath(foreign.id)), foreign, foreignValue);
    }, { timeout: 120_000 });
  } finally { await context.close(); }
});
