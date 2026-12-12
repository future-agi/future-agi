import { test, expect } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// UNEXECUTED DRAFT: no attach/managed run or one-sided fallibility proof yet.
// The lead must regenerate the upload/table contracts and enable the launch surface.
// Known runtime blocker: the legacy foreign table reader returns 400; acceptance
// requires 404 below. Do not skip that assertion or accept 400 as isolation proof.
// Routes: futureagi/model_hub/urls.py; request bodies: serializers/contracts.py
// CreateDatasetFromLocalFileRequestSerializer and serializers/manual_dataset.py.
const UPLOAD = '/model-hub/develops/create-dataset-from-local-file/';
const CREATE = '/model-hub/develops/create-dataset-manually/';
const LIST = '/model-hub/develops/get-datasets/';
// e2e/README.md Writing a flow: UI first-paint budget, not a CDC wait.
const UI_READY = 60_000;
// ImportPreviewPane.jsx: Role of <column>; importFile.js: ROLE_OPTIONS.
const ROLE_COLUMNS = [
  { name: 'external_id', role: 'id', label: 'ID' },
  { name: 'question', role: 'input', label: 'Input' },
  { name: 'answer', role: 'expected', label: 'Expected' },
  { name: 'context', role: 'metadata', label: 'Metadata' },
  { name: 'labels', role: 'tags', label: 'Tags' },
  { name: 'partition', role: 'split', label: 'Split' },
  { name: 'discarded', role: 'ignore', label: 'Ignore' },
] as const;

type Created = {
  result: { dataset_id: string; rows_created: number; columns_created: number };
};
type Uploaded = {
  result: {
    dataset_id: string;
    dataset_name: string;
    estimated_rows: number;
    estimated_columns: number;
  };
};
type Progress = {
  result: {
    dataset_id: string;
    dataset_name: string;
    processing_status: string;
    is_completed: boolean;
    is_failed: boolean;
  };
};
// GetDatasetTableView + dataset_row_state.attach_row_state + project_split_membership.
type Table = {
  result: {
    column_config: {
      id: string;
      name: string;
      data_type: string;
      role: string;
    }[];
    table: ({
      row_id: string;
      row_meta: { metadata: { tags: string[] }; split_ids: string[] };
    } & Record<string, unknown>)[];
  };
};
type Listed = {
  result: { datasets: { id: string; name: string }[]; total_count: number };
};
type StoredDataset = {
  id: string;
  name: string;
  organization_id: string;
  workspace_id: string;
  column_order: string[];
  column_config: Record<
    string,
    { is_visible: boolean; is_frozen: null; role: string }
  >;
};
type StoredColumn = { id: string; name: string; data_type: string };
type StoredRow = { id: string; order: number; metadata: { tags: string[] } };
type StoredCell = { row_id: string; column_id: string; value: string };
type StoredSplit = { id: string; name: string; row_ids: string[] };

test(
  'DSX-WALK-IN-12: Import every column role and reopen exact values without exposing another tenant’s data',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'DSX-WALK-IN-12',
      area: 'dsx-walks',
      userGoal:
        'Import ID, Input, Expected, Metadata, Tags, Split and Ignore roles and retain their semantics across reloads within the owning tenant',
      steps: [
        'seed an organization-B control dataset through the manual-create API and attach its identifiers',
        'open New dataset then Upload a file, preview a synthetic CSV and select all seven roles',
        'import and wait for worker completion; assert exact grid headers and retained values before and after reload',
        'read exact roles, retained rows, tags and split memberships through API and Postgres',
        'require foreign progress/read/write 404 responses and empty foreign lists, then re-read both owners’ unchanged data',
      ],
      backendChecks: [
        'multipart upload sends the exact column_roles object; completion reports the minted dataset id and name',
        'duplicate imported ID retains the last record; Ignore, Tags and Split are not ordinary columns',
        'Postgres dataset scope, column_config, ordered cells, row tags and split memberships match exact expected values',
        'table API agrees with persisted roles, cells, tags and split ids after reload',
        'other tenant cannot list, read or append to the imported dataset; both tenant records remain unchanged',
      ],
    }),
  },
  async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
    test.setTimeout(900_000);
    // 13 UI steps * 60s + ASYNC_JOB 60s + 60s API/PG/provisioning headroom.
    // Direct PG reads follow completed atomic publication; no CDC mirror is queried.
    const a = scopes.ownerA;
    const b = scopes.ownerB;
    expect(a.organizationId).not.toBe(b.organizationId);
    expect(a.workspaceId).not.toBe(b.workspaceId);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const name = `e2e-column-roles-${suffix}`;
    const controlName = `e2e-control-column-roles-${suffix}`;
    const train = `train-${suffix}`;
    const holdout = `holdout-${suffix}`;
    const alpha = `alpha-${suffix}`;
    const beta = `beta-${suffix}`;
    const stale = `stale-${suffix}`;
    const seeded = await scopes.send<Created>(b, 'POST', CREATE, {
      dataset_name: controlName,
      number_of_rows: 0,
      number_of_columns: 1,
      columns: [{ name: 'private_b', type: 'text', role: 'input' }],
    });
    expect(seeded.status).toBe(200);
    expect(seeded.body.result).toMatchObject({
      rows_created: 0,
      columns_created: 1,
    });
    const otherId = seeded.body.result.dataset_id;
    await testInfo.attach('seeded-control', {
      contentType: 'application/json',
      body: JSON.stringify({
        datasetId: otherId,
        organizationId: b.organizationId,
        workspaceId: b.workspaceId,
      }),
    });

    // file_import_column_roles.plan_column_roles: last nonblank ID wins, in retained
    // file order; tags deduplicate; split and ignore columns are not published cells.
    const csv = [
      'external_id,question,answer,context,labels,partition,discarded',
      `repeat-${suffix},old-question-${suffix},old-answer-${suffix},old-context-${suffix},${stale},obsolete-${suffix},ignored-old-${suffix}`,
      `unique-${suffix},unique-question-${suffix},unique-answer-${suffix},unique-context-${suffix},${beta},${holdout},ignored-unique-${suffix}`,
      `repeat-${suffix},new-question-${suffix},new-answer-${suffix},new-context-${suffix},${alpha}|${beta}|${alpha},${train},ignored-new-${suffix}`,
      '',
    ].join('\n');
    const expectedValues = [
      [
        `unique-${suffix}`,
        `unique-question-${suffix}`,
        `unique-answer-${suffix}`,
        `unique-context-${suffix}`,
      ],
      [
        `repeat-${suffix}`,
        `new-question-${suffix}`,
        `new-answer-${suffix}`,
        `new-context-${suffix}`,
      ],
    ];
    const expectedColumns = [
      { name: 'external_id', data_type: 'text', role: 'id' },
      { name: 'question', data_type: 'text', role: 'input' },
      { name: 'answer', data_type: 'text', role: 'expected' },
      { name: 'context', data_type: 'text', role: 'metadata' },
    ];
    const expectedTags = [[beta], [alpha, beta]];
    const roles = Object.fromEntries(
      ROLE_COLUMNS.map((column) => [column.name, column.role]),
    );
    const context = await scopes.openContext(browser, a);
    try {
      // Existing scope fixture admits localhost only; abort unrelated browser egress.
      const origins = new Set([
        new URL(E2E.appUrl).origin,
        new URL(E2E.apiUrl).origin,
      ]);
      await context.route('**/*', (route) =>
        origins.has(new URL(route.request().url()).origin)
          ? route.continue()
          : route.abort('blockedbyclient'),
      );
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      await page.setViewportSize({ width: 1800, height: 1000 });
      await test.step(
        'Open the file import dialog from the dataset landing page',
        async () => {
          await page.goto('/dashboard/develop', {
            waitUntil: 'domcontentloaded',
          });
          await page
            .getByRole('button', { name: 'New dataset', exact: true })
            .click();
          await page.getByText('Upload a file', { exact: true }).click();
        },
        { timeout: UI_READY },
      );
      const dialog = page.getByRole('dialog', {
        name: 'Upload a file',
        exact: true,
      });
      await test.step(
        'Preview the complete synthetic file',
        async () => {
          await dialog.locator('input[type="file"]').setInputFiles({
            name: 'column-roles.csv',
            mimeType: 'text/csv',
            buffer: Buffer.from(csv),
          });
          await dialog
            .getByPlaceholder('Dataset name', { exact: true })
            .fill(name);
          const preview = dialog.getByRole('table', {
            name: 'File preview',
            exact: true,
          });
          await expect(preview.locator('tbody tr')).toHaveCount(3, {
            timeout: UI_READY,
          });
          for (const [index, line] of csv
            .trimEnd()
            .split('\n')
            .slice(1)
            .entries()) {
            await expect(
              preview.locator('tbody tr').nth(index).locator('td'),
            ).toHaveText([String(index + 1), ...line.split(',')], {
              timeout: UI_READY,
            });
          }
        },
        { timeout: UI_READY },
      );
      for (const column of ROLE_COLUMNS) {
        await test.step(
          `Select the ${column.label} role`,
          async () => {
            const picker = dialog.getByRole('combobox', {
              name: `Role of ${column.name}`,
              exact: true,
            });
            await picker.click();
            await page
              .getByRole('option', { name: column.label, exact: true })
              .click();
            await expect(picker).toHaveText(column.label, {
              timeout: UI_READY,
            });
          },
          { timeout: UI_READY },
        );
      }
      const id = await test.step(
        'Submit the role map and attach the created identity',
        async () => {
          const pending = page.waitForResponse(
            (response) =>
              new URL(response.url()).pathname === UPLOAD &&
              response.request().method() === 'POST',
            { timeout: UI_READY },
          );
          // UploadFileModal.jsx uses parsed.total (3), not the post-deduplication count.
          await dialog
            .getByRole('button', { name: 'Import 3 rows', exact: true })
            .click();
          const response = await pending;
          expect(response.status()).toBe(200);
          const multipart = response
            .request()
            .postDataBuffer()!
            .toString('utf8');
          expect(multipart).toContain(
            `name="new_dataset_name"\r\n\r\n${name}\r\n`,
          );
          expect(multipart).toContain(
            'name="model_type"\r\n\r\nGenerativeLLM\r\n',
          );
          expect(multipart).toContain(
            'name="file"; filename="column-roles.csv"',
          );
          expect(multipart).toContain(csv);
          const roleParts = [
            ...multipart.matchAll(/name="column_roles"\r\n\r\n([^\r\n]+)\r\n/g),
          ];
          expect(roleParts).toHaveLength(1);
          expect(JSON.parse(roleParts[0][1])).toEqual(roles);
          const uploaded = ((await response.json()) as Uploaded).result;
          expect(uploaded).toMatchObject({
            dataset_name: name,
            estimated_rows: 2,
            estimated_columns: 4,
          });
          expect(uploaded.dataset_id).not.toBe(otherId);
          await testInfo.attach('uploaded-identities', {
            contentType: 'application/json',
            body: JSON.stringify({
              datasetId: uploaded.dataset_id,
              organizationId: a.organizationId,
              workspaceId: a.workspaceId,
              otherDatasetId: otherId,
              otherOrganizationId: b.organizationId,
              otherWorkspaceId: b.workspaceId,
            }),
          });
          return uploaded.dataset_id;
        },
        { timeout: UI_READY },
      );
      const progressPath = `/model-hub/develops/dataset-creation-progress/${id}/`;
      await expect
        .poll(async () => {
          const progress = await scopes.send<Progress>(a, 'GET', progressPath);
          expect(progress.status).toBe(200);
          expect(progress.body.result.is_failed).toBe(false);
          return progress.body.result;
        }, POLL.ASYNC_JOB)
        .toMatchObject({
          dataset_id: id,
          dataset_name: name,
          processing_status: 'completed',
          is_completed: true,
          is_failed: false,
        });

      const tablePath = `/model-hub/develops/${id}/get-dataset-table/`;
      const params = { current_page_index: 0, page_size: 25 };
      const read = async () => {
        const response = await scopes.send<Table>(
          a,
          'GET',
          tablePath,
          undefined,
          params,
        );
        expect(response.status).toBe(200);
        return response.body.result;
      };
      const stored = await read();
      expect(
        stored.column_config.map(({ name, data_type, role }) => ({
          name,
          data_type,
          role,
        })),
      ).toEqual(expectedColumns);
      expect(
        stored.table.map((row) =>
          stored.column_config.map(
            (column) => (row[column.id] as { cell_value: string }).cell_value,
          ),
        ),
      ).toEqual(expectedValues);
      expect(stored.table.map((row) => row.row_meta.metadata.tags)).toEqual(
        expectedTags,
      );
      const columnIds = stored.column_config.map((column) => column.id);
      const rowIds = stored.table.map((row) => row.row_id);
      expect(new Set(rowIds).size).toBe(2);
      await testInfo.attach('persisted-identities', {
        contentType: 'application/json',
        body: JSON.stringify({
          datasetId: id,
          columnIds,
          rowIds,
        }),
      });

      // models/develop_dataset.py and models/dataset_splits.py: actual PG tables,
      // Row.order and Dataset.column_order define order. Only SELECTs, bound IDs.
      const storage = async () => ({
        datasets: await probe.pg<StoredDataset>(
          `SELECT id, name, organization_id, workspace_id, column_order, column_config
        FROM model_hub_dataset WHERE id=ANY($1::uuid[]) AND NOT deleted ORDER BY name`,
          [[id, otherId]],
        ),
        columns: await probe.pg<StoredColumn>(
          `SELECT c.id, c.name, c.data_type FROM model_hub_column c
        JOIN model_hub_dataset d ON d.id=c.dataset_id WHERE d.id=$1 AND NOT c.deleted
        ORDER BY array_position(d.column_order, c.id::text)`,
          [id],
        ),
        rows: await probe.pg<StoredRow>(
          `SELECT id, "order", metadata FROM model_hub_row
        WHERE dataset_id=$1 AND NOT deleted ORDER BY "order", id`,
          [id],
        ),
        cells: await probe.pg<StoredCell>(
          `SELECT c.row_id, c.column_id, c.value FROM model_hub_cell c
        JOIN model_hub_row r ON r.id=c.row_id JOIN model_hub_dataset d ON d.id=c.dataset_id
        WHERE c.dataset_id=$1 AND r.dataset_id=$1 AND NOT c.deleted AND NOT r.deleted
        ORDER BY r."order", array_position(d.column_order, c.column_id::text)`,
          [id],
        ),
        splits: await probe.pg<StoredSplit>(
          `SELECT s.id, s.name,
        COALESCE(array_agg(m.row_id::text ORDER BY r."order") FILTER (WHERE m.row_id IS NOT NULL), ARRAY[]::text[]) AS row_ids
        FROM model_hub_datasetsplit s LEFT JOIN model_hub_datasetsplitmembership m ON m.split_id=s.id
        LEFT JOIN model_hub_row r ON r.id=m.row_id WHERE s.dataset_id=$1 GROUP BY s.id, s.name ORDER BY s.name`,
          [id],
        ),
        controlRows: await probe.pg<{ id: string }>(
          'SELECT id FROM model_hub_row WHERE dataset_id=$1 AND NOT deleted ORDER BY id',
          [otherId],
        ),
      });
      const snapshot = await storage();
      expect(
        snapshot.datasets.map(
          ({ id, name, organization_id, workspace_id }) => ({
            id,
            name,
            organization_id,
            workspace_id,
          }),
        ),
      ).toEqual([
        {
          id,
          name,
          organization_id: a.organizationId,
          workspace_id: a.workspaceId,
        },
        {
          id: otherId,
          name: controlName,
          organization_id: b.organizationId,
          workspace_id: b.workspaceId,
        },
      ]);
      expect(snapshot.datasets[0].column_order).toEqual(columnIds);
      expect(snapshot.datasets[0].column_config).toEqual(
        Object.fromEntries(
          columnIds.map((columnId, index) => [
            columnId,
            {
              is_visible: true,
              is_frozen: null,
              role: expectedColumns[index].role,
            },
          ]),
        ),
      );
      expect(snapshot.columns).toEqual(
        stored.column_config.map(({ id, name, data_type }) => ({
          id,
          name,
          data_type,
        })),
      );
      expect(snapshot.rows).toEqual(
        rowIds.map((rowId, index) => ({
          id: rowId,
          order: index,
          metadata: { tags: expectedTags[index] },
        })),
      );
      expect(snapshot.cells).toEqual(
        expectedValues.flatMap((values, index) =>
          values.map((value, col) => ({
            row_id: rowIds[index],
            column_id: columnIds[col],
            value,
          })),
        ),
      );
      expect(
        snapshot.splits.map(({ name, row_ids }) => ({ name, row_ids })),
      ).toEqual([
        { name: holdout, row_ids: [rowIds[0]] },
        { name: train, row_ids: [rowIds[1]] },
      ]);
      expect(stored.table.map((row) => row.row_meta.split_ids)).toEqual(
        snapshot.splits.map((split) => [split.id]),
      );
      expect(snapshot.controlRows).toEqual([]);
      await testInfo.attach('persisted-splits', {
        contentType: 'application/json',
        body: JSON.stringify({
          datasetId: id,
          splitIds: snapshot.splits.map((split) => split.id),
        }),
      });

      for (const reload of [false, true]) {
        await test.step(
          reload
            ? 'Reload and inspect the retained grid values'
            : 'Inspect the completed grid values',
          async () => {
            if (reload) await page.reload({ waitUntil: 'domcontentloaded' });
            await expect(dialog).toBeHidden({ timeout: UI_READY });
            await expect(page).toHaveURL(
              new RegExp(`/dashboard/develop/${id}(?:[/?]|$)`),
              { timeout: UI_READY },
            );
            // AG Grid column IDs are the persisted column UUIDs (classic dataset grid).
            for (const [index, column] of stored.column_config.entries()) {
              await expect(
                page
                  .locator(`.ag-header-cell[col-id="${column.id}"]`)
                  .getByText(column.name, { exact: true }),
              ).toHaveText(column.name, { timeout: UI_READY });
              await expect(
                page.locator(`.ag-row [col-id="${column.id}"]`),
              ).toHaveText(
                expectedValues.map((values) => values[index]),
                { timeout: UI_READY },
              );
            }
            for (const label of ['labels', 'partition', 'discarded']) {
              await expect(
                page
                  .locator('.ag-header-cell')
                  .getByText(label, { exact: true }),
              ).toHaveCount(0, { timeout: UI_READY });
            }
          },
          { timeout: UI_READY },
        );
      }
      expect(await read()).toEqual(stored);

      // B's own positive control prevents an unconditionally empty list from passing.
      const controlPath = `/model-hub/develops/${otherId}/get-dataset-table/`;
      const controlBefore = await scopes.send<Table>(
        b,
        'GET',
        controlPath,
        undefined,
        params,
      );
      expect(controlBefore.status).toBe(200);
      expect(controlBefore.body.result.table).toEqual([]);
      expect(
        controlBefore.body.result.column_config.map(
          ({ name, data_type, role }) => ({ name, data_type, role }),
        ),
      ).toEqual([{ name: 'private_b', data_type: 'text', role: 'input' }]);
      for (const [actor, ownId, ownName, foreignName] of [
        [a, id, name, controlName],
        [b, otherId, controlName, name],
      ] as const) {
        const listed = await scopes.send<Listed>(
          actor,
          'GET',
          LIST,
          undefined,
          { search_text: suffix, page: 0, page_size: 25 },
        );
        expect(listed.status).toBe(200);
        expect(listed.body.result.total_count).toBe(1);
        expect(
          listed.body.result.datasets.map(({ id, name }) => ({ id, name })),
        ).toEqual([{ id: ownId, name: ownName }]);
        const foreign = await scopes.send<Listed>(
          actor,
          'GET',
          LIST,
          undefined,
          { search_text: foreignName, page: 0, page_size: 25 },
        );
        expect(foreign.status).toBe(200);
        expect(foreign.body.result.datasets).toEqual([]);
        expect(foreign.body.result.total_count).toBe(0);
      }
      await test.step(
        'Refuse foreign reads and writes without changing either owner',
        async () => {
          expect((await scopes.send(b, 'GET', progressPath)).status).toBe(404);
          expect(
            (
              await scopes.send(
                b,
                'POST',
                `/model-hub/develops/${id}/add_empty_rows/`,
                { num_rows: 1 },
              )
            ).status,
          ).toBe(404);
          // Soft assertions still FAIL the test; they allow the unchanged-state checks
          // to run despite the known legacy 400. No expected-failure marker or skip.
          expect
            .soft(
              (await scopes.send(b, 'GET', tablePath, undefined, params))
                .status,
            )
            .toBe(404);
          expect
            .soft(
              (await scopes.send(a, 'GET', controlPath, undefined, params))
                .status,
            )
            .toBe(404);
          expect(await read()).toEqual(stored);
          expect(
            await scopes.send<Table>(b, 'GET', controlPath, undefined, params),
          ).toEqual(controlBefore);
          expect(await storage()).toEqual(snapshot);
        },
        { timeout: UI_READY },
      );
    } finally {
      await context.close();
      // scopeActors and scopeProbe fixtures dispose their request clients/probes.
    }
  },
);
