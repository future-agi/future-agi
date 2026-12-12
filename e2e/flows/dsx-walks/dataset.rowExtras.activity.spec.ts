import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

type Event = {
  id: string; type: string; subject: string; action: string; actor_id: string | null;
  actor: string; cell_id: string | null; column_id: string | null; column: string | null;
  before: string | null; after: string | null;
};
type History = { status: boolean; result: {
  events: Event[]; next_cursor: string | null; has_more: boolean;
} };
type TableRow = { row_id: string } & Record<string, unknown>;
type Table = { status: boolean; result: {
  table: TableRow[]; column_config: { id: string; name: string }[];
} };
type Seed = {
  dataset: string; name: string; row: string; column: string; cell: string;
  values: string[]; initialEvents: number;
};
type StoredEvent = {
  id: string; row_id: string; subject: string; action: string; actor_id: string | null;
  actor: string; cell_id: string | null; column_id: string | null; column_name: string;
  before_value: string | null; after_value: string | null;
  organization_id: string; workspace_id: string;
};
const tablePath = (dataset: string) => `/model-hub/develops/${dataset}/get-dataset-table/`;
const activityPath = (seed: Seed) => `/model-hub/datasets/${seed.dataset}/rows/${seed.row}/activity/`;

// At b6411f0929993f3c235c0a21c9af719397be78ef, COLLAB-02 covers the tab host
// only. This walk covers the history owner's chips, diff and cursor controls.
// The candidate must claim the surface; no test-side launch override is used.
test('@DSX-WALK-COLLAB-11: Read, filter and expand persisted row activity, load older edits, and refuse another organization.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-COLLAB-11', area: 'dsx-walks',
    userGoal: 'Reach row history from Datasets, inspect exact cell changes and older activity without exposing another tenant.',
    steps: ['seed a named dataset and cell edits through the API in each organization',
      'click the dataset, its grid cell and Activity; expand and collapse the newest diff',
      'select Edits, load older activity through the real cursor and reload the filtered deep link',
      'open the second organization’s own history and refuse its reads and writes against the first'],
    backendChecks: ['event ids, actor, column and before/after values match PostgreSQL row activity',
      'the first page has 50 events and older pages append without overlap',
      'columns-only and activity reads return 404/not_found across organizations',
      'refused foreign cell edits leave cell values and the entire activity history unchanged'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(600_000);
  const actors = [scopes.ownerA, scopes.ownerB];
  const seeds: Seed[] = [];
  for (const [index, actor] of actors.entries()) {
    const name = `${scopes.prefix}-row-history-${index}`;
    const created = await actor.api.post<{ status: boolean; result: {
      dataset_id: string; rows_created: number; columns_created: number;
    } }>('/model-hub/develops/create-dataset-manually/', {
      dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: 1,
      number_of_columns: 1, columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    expect(created.status).toBe(true);
    expect(created.result).toMatchObject({ rows_created: 1, columns_created: 1 });
    const dataset = created.result.dataset_id;
    await testInfo.attach(`created-dataset-${index}`, { contentType: 'application/json',
      body: JSON.stringify({ dataset, name, organization: actor.organizationId,
        workspace: actor.workspaceId, user: actor.userId }) });
    const table = await actor.api.get<Table>(tablePath(dataset));
    expect(table.status).toBe(true);
    expect(table.result.table).toHaveLength(1);
    expect(table.result.column_config).toHaveLength(1);
    expect(table.result.column_config[0].name).toBe('input');
    const row = table.result.table[0].row_id;
    const column = table.result.column_config[0].id;
    const cell = (table.result.table[0][column] as { cell_id: string }).cell_id;
    expect(cell).toBeTruthy();
    const seed: Seed = { dataset, name, row, column, cell, values: [], initialEvents: 0 };
    seeds.push(seed);
    await testInfo.attach(`seeded-row-${index}`, { contentType: 'application/json',
      body: JSON.stringify({ dataset, row, column, cell }) });
    const initial = await actor.api.get<History>(activityPath(seed), { page_size: 100 });
    expect(initial.status).toBe(true);
    expect(initial.result.has_more).toBe(false);
    seed.initialEvents = initial.result.events.length;
    // 52 persisted edits make the newest 50-event page consist of cell edits,
    // leaving older edits and the original creation events for Show older.
    for (let edit = 0; edit < (index === 0 ? 52 : 2); edit++) {
      const value = `${name}-value-${edit}`;
      const saved = await actor.api.post<{ status: boolean }>(
        `/model-hub/develops/${dataset}/update_cell_value/`,
        { row_id: row, column_id: column, new_value: value });
      expect(saved.status).toBe(true);
      seed.values.push(value);
    }
    const columns = await actor.api.get<{ status: boolean; result: {
      column_config: { id: string; name: string }[];
    } }>(tablePath(dataset), { column_config_only: 'true' });
    expect(columns.status).toBe(true);
    expect(columns.result.column_config.map(c => ({ id: c.id, name: c.name })))
      .toEqual([{ id: column, name: 'input' }]);
  }

  const storedEvents = () => probe.pg<StoredEvent>(
    `SELECT h.id::text, h.row_id, h.subject, h.action, h.actor_id, h.actor,
       h.cell_id, h.column_id, h.column_name, h.before_value, h.after_value,
       d.organization_id, d.workspace_id
     FROM model_hub_rowactivity h JOIN model_hub_row r ON r.id=h.row_id
     JOIN model_hub_dataset d ON d.id=r.dataset_id
     WHERE r.id=ANY($1::uuid[]) ORDER BY h.at DESC, h.id DESC`, [seeds.map(s => s.row)]);
  const storedCells = () => probe.pg<{ id: string; value: string }>(
    'SELECT id, value FROM model_hub_cell WHERE id=ANY($1::uuid[]) ORDER BY id',
    [seeds.map(s => s.cell)]);
  const eventsBefore = await storedEvents();
  const cellsBefore = await storedCells();
  expect(cellsBefore).toHaveLength(2);
  const histories: History[] = [];
  for (const [index, seed] of seeds.entries()) {
    const actor = actors[index];
    const history = await actor.api.get<History>(activityPath(seed), { page_size: 100 });
    histories.push(history);
    await testInfo.attach(`seeded-activity-${index}`, { contentType: 'application/json',
      body: JSON.stringify({ dataset: seed.dataset, row: seed.row,
        eventIds: history.result.events.map(e => e.id) }) });
    expect(history.status).toBe(true);
    expect(history.result).toMatchObject({ has_more: false, next_cursor: null });
    expect(history.result.events).toHaveLength(seed.initialEvents + seed.values.length);
    expect(history.result.events[0]).toMatchObject({ type: 'edit', action: 'edit',
      actor_id: actor.userId, cell_id: seed.cell, column_id: seed.column, column: 'input',
      before: seed.values[seed.values.length - 2], after: seed.values[seed.values.length - 1] });
    const stored = eventsBefore.filter(e => e.row_id === seed.row);
    expect(history.result.events.map(e => e.id)).toEqual(stored.map(e => e.id));
    for (const [position, event] of history.result.events.entries()) {
      expect(stored[position]).toMatchObject({ id: event.id, subject: event.subject,
        action: event.action, actor_id: event.actor_id, actor: event.actor,
        cell_id: event.cell_id, column_id: event.column_id, column_name: event.column ?? '',
        before_value: event.before, after_value: event.after,
        organization_id: actor.organizationId, workspace_id: actor.workspaceId });
    }
    expect(cellsBefore.find(c => c.id === seed.cell)?.value).toBe(seed.values[seed.values.length - 1]);
  }

  for (const [index, seed] of seeds.entries()) {
    const actor = actors[index];
    const events = histories[index].result.events;
    const firstPage = await actor.api.get<History>(activityPath(seed), { page_size: 50 });
    expect(firstPage.result.events.map(e => e.id)).toEqual(events.slice(0, 50).map(e => e.id));
    const context = await scopes.openContext(browser, actor);
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      return ['localhost', '127.0.0.1'].includes(url.hostname) || ['data:', 'blob:'].includes(url.protocol)
        ? route.continue() : route.abort('blockedbyclient');
    });
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(60_000);
      await page.setViewportSize({ width: 1600, height: 1000 });
      // Landing -> dataset -> grid row -> Activity, not a directly mounted panel.
      await page.goto(`/dashboard/develop?q=${encodeURIComponent(seed.name)}`);
      await page.getByRole('grid', { name: 'Datasets', exact: true })
        .getByRole('link', { name: seed.name, exact: true }).click();
      const gridCell = page.locator(`.ag-row[row-id="${seed.row}"] .ag-cell[col-id="${seed.column}"]`);
      await expect(gridCell).toContainText(seed.values[seed.values.length - 1]);
      await gridCell.click();
      await expect(page.getByTestId('row-tab-row')).toHaveAttribute('aria-selected', 'true');
      const loaded = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === activityPath(seed) && url.searchParams.get('page_size') === '50'
          && !url.searchParams.has('cursor') && response.request().method() === 'GET';
      });
      await page.getByTestId('row-tab-activity').click();
      const response = await loaded;
      expect(response.status()).toBe(200);
      const browserPage = (await response.json()) as History;
      expect(browserPage.status).toBe(true);
      expect(browserPage.result.events).toEqual(firstPage.result.events);
      expect(browserPage.result.has_more).toBe(firstPage.result.has_more);
      await expect(page.getByTestId('row-tab-activity')).toHaveAttribute('aria-selected', 'true');
      const countLabel = `${firstPage.result.events.length}${firstPage.result.has_more ? '+' : ''}`;
      await expect(page.getByTestId('activity-chip-all')).toHaveText(`All ${countLabel}`);
      await expect(page.getByTestId('activity-chip-edits')).toHaveText(`Edits ${countLabel}`);
      const feed = page.getByTestId('activity-feed');
      await expect(feed.getByText(`${events[0].actor} changed input`, { exact: true }))
        .toHaveCount(firstPage.result.events.filter(e => e.action === 'edit').length);
      for (const chip of ['runs', 'annotations', 'splits'])
        await expect(page.getByTestId(`activity-chip-${chip}`)).toHaveCount(0);
      await feed.getByRole('button', { name: 'Show diff', exact: true }).first().click();
      await expect(feed.getByRole('button', { name: 'Hide diff', exact: true }))
        .toHaveAttribute('aria-expanded', 'true');
      for (const value of seed.values.slice(-2))
        await expect(feed.getByText(value, { exact: true })).toBeVisible();
      await feed.getByRole('button', { name: 'Hide diff', exact: true }).click();
      await expect(feed.getByText(seed.values[seed.values.length - 1], { exact: true })).toHaveCount(0);
      await page.getByTestId('activity-chip-edits').click();
      await expect(page.getByTestId('activity-chip-edits')).toHaveAttribute('aria-pressed', 'true');
      await expect.poll(() => new URL(page.url()).searchParams.get('ract')).toBe('edits');
      if (index === 0) {
        expect(firstPage.result.has_more).toBe(true);
        expect(browserPage.result.next_cursor).toEqual(expect.any(String));
        // Signed cursors include a timestamp. Follow the browser's response,
        // not the separate API baseline, even when both list the same events.
        const olderRead = page.waitForResponse(r => {
          const url = new URL(r.url());
          return r.request().method() === 'GET' && url.pathname === activityPath(seed)
            && url.searchParams.get('page_size') === '50'
            && url.searchParams.get('cursor') === browserPage.result.next_cursor;
        });
        await page.getByRole('button', { name: 'Show older activity', exact: true }).click();
        const olderResponse = await olderRead;
        expect(olderResponse.status()).toBe(200);
        const older = (await olderResponse.json()) as History;
        expect(older.status).toBe(true);
        expect(older.result).toMatchObject({ has_more: false, next_cursor: null });
        expect([...browserPage.result.events, ...older.result.events].map(e => e.id))
          .toEqual(events.map(e => e.id));
        await expect(page.getByTestId('activity-chip-all')).toHaveText(`All ${events.length}`);
        await expect(page.getByTestId('activity-chip-edits')).toHaveText(`Edits ${events.length}`);
        await expect(feed.getByText(`${events[0].actor} changed input`, { exact: true })).toHaveCount(52);
      } else {
        expect(firstPage.result.has_more).toBe(false);
      }
      await expect(page.getByTestId('activity-load-more')).toHaveCount(0);
      await page.getByTestId('activity-chip-all').click();
      await expect(page.getByTestId('activity-chip-all')).toHaveAttribute('aria-pressed', 'true');
      await page.getByTestId('activity-chip-edits').click();
      await page.reload();
      await expect(page.getByTestId('row-tab-activity')).toHaveAttribute('aria-selected', 'true');
      await expect(page.getByTestId('activity-chip-edits')).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByTestId('activity-chip-all')).toHaveText(`All ${countLabel}`);
      await expect.poll(() => new URL(page.url()).searchParams.get('row')).toBe(seed.row);
      if (index === 1) {
        const foreignSearch = page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === '/model-hub/develops/get-datasets/'
            && url.searchParams.get('search_text') === seeds[0].name;
        });
        await page.goto(`/dashboard/develop?q=${encodeURIComponent(seeds[0].name)}`);
        const searched = await foreignSearch;
        expect(searched.status()).toBe(200);
        expect((await searched.json()).result).toMatchObject({ datasets: [], total_count: 0 });
        await expect(page.getByRole('link', { name: seeds[0].name, exact: true })).toHaveCount(0);
      }
    } finally { await context.close(); }
  }

  const [own, other] = seeds;
  for (const path of [activityPath(own), `${tablePath(own.dataset)}?column_config_only=true`]) {
    const denied = await scopes.send<{ status: boolean; code: string }>(scopes.ownerB, 'GET', path);
    expect(denied.status).toBe(404);
    expect(denied.body).toMatchObject({ status: false, code: 'not_found' });
    expect(JSON.stringify(denied.body)).not.toContain(own.values[own.values.length - 1]);
  }
  for (const dataset of [own.dataset, other.dataset]) {
    const denied = await scopes.send<{ status: boolean; code: string }>(scopes.ownerB, 'POST',
      `/model-hub/develops/${dataset}/update_cell_value/`,
      { row_id: own.row, column_id: own.column, new_value: `${scopes.prefix}-forbidden` });
    expect(denied.status).toBe(404);
    expect(denied.body).toMatchObject({ status: false, code: 'not_found' });
  }
  expect(await storedCells()).toEqual(cellsBefore);
  expect(await storedEvents()).toEqual(eventsBefore);
  const reread = await scopes.ownerA.api.get<History>(activityPath(own), { page_size: 100 });
  expect(reread.result.events).toEqual(histories[0].result.events);
});
