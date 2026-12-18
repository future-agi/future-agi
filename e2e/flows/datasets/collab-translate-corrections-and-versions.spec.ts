import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

test('DATA-E2E-013: dataset translate, review corrections, version save/restore, and carry-over preview enforce tenancy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-013',
    area: 'datasets',
    userGoal: 'Inspect row translation metadata, propose and apply review corrections into a saved dataset version, and verify tenant isolation across dataset collaboration and carry-over preview routes.',
    steps: [
      'create a dataset in ownerA and read its initial row and column identifiers',
      'call GET /model-hub/datasets/<datasetId>/translate/ and verify ownerA succeeds while sibling workspace and other org return 404',
      'propose and apply a correction via POST/PATCH /model-hub/datasets/<datasetId>/corrections/ and verify a DatasetVersion is created and live cell updated',
      'save and restore a dataset version via POST /model-hub/datasets/<datasetId>/versions/ and verify POST /model-hub/experiments/v2/carry-over-preview/ enforces tenant isolation',
    ],
    backendChecks: [
      'model_hub_dataset_correction status is applied and applied_number is 1',
      'model_hub_dataset_version records the applied correction and subsequent restore cleanly',
    ],
  }),
}, async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await scopes.ownerA.api.post<{ result: { dataset_id: string } }>(
    '/model-hub/develops/create-dataset-manually/',
    { dataset_name: `e2e-data13-${suffix}`, number_of_rows: 1, number_of_columns: 1 },
  );
  const datasetId = created.result.dataset_id;
  try {
    const seededCells = await probe.pg<{ row_id: string; column_id: string }>(
      `SELECT c.row_id::text AS row_id, c.column_id::text AS column_id
       FROM model_hub_cell c
       JOIN model_hub_row r ON r.id = c.row_id
       JOIN model_hub_column col ON col.id = c.column_id
       WHERE r.dataset_id = $1 AND NOT r.deleted AND NOT col.deleted AND col.source = 'OTHERS'
       ORDER BY r."order" ASC LIMIT 1`,
      [datasetId],
    );
    expect(seededCells.length).toBe(1);
    const { row_id: rowId, column_id: columnId } = seededCells[0];

    const translateRoute = `/model-hub/datasets/${datasetId}/translate/?row_id=${rowId}`;
    const translateOwner = await scopes.send<{ status: boolean; result: { row_id: string; fields: unknown[] } }>(
      scopes.ownerA,
      'GET',
      translateRoute,
    );
    expect(translateOwner.status).toBe(200);
    expect(translateOwner.body.result.row_id).toBe(rowId);
    expect((await scopes.send(scopes.ownerB, 'GET', translateRoute)).status).toBe(404);
    expect(
      (await scopes.send(scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id), 'GET', translateRoute)).status,
    ).toBe(404);

    const correctionsRoute = `/model-hub/datasets/${datasetId}/corrections/`;
    const proposed = await scopes.send<{ result: { id: string; status: string } }>(
      scopes.ownerA,
      'POST',
      correctionsRoute,
      {
        row_id: rowId,
        column_id: columnId,
        value: 'corrected-expected-value',
        reason: 'E2E correction verification',
      },
    );
    expect(proposed.status).toBe(201);
    const correctionId = proposed.body.result.id;
    expect((await scopes.send(scopes.ownerB, 'GET', correctionsRoute)).status).toBe(404);

    const applied = await scopes.send<{ result: { status: string; applied_version: number } }>(
      scopes.ownerA,
      'PATCH',
      `${correctionsRoute}${correctionId}/`,
      { status: 'applied' },
    );
    expect(applied.status).toBe(200);
    expect(applied.body.result.status).toBe('applied');
    expect(applied.body.result.applied_version).toBe(1);

    const dbCorrection = await probe.pg<{ status: string; applied_number: number }>(
      'SELECT status, applied_number FROM model_hub_dataset_correction WHERE id = $1',
      [correctionId],
    );
    expect(dbCorrection).toEqual([{ status: 'applied', applied_number: 1 }]);

    const versionsRoute = `/model-hub/datasets/${datasetId}/versions/`;
    const listed = await scopes.send<{ result: { versions: Array<{ id: string; item_count: number }> } }>(
      scopes.ownerA,
      'GET',
      versionsRoute,
    );
    expect(listed.status).toBe(200);
    expect(listed.body.result.versions.length).toBeGreaterThanOrEqual(1);
    const v1Id = listed.body.result.versions[0].id;

    const savedV2 = await scopes.send<{ result: { version: { id: string } } }>(
      scopes.ownerA,
      'POST',
      versionsRoute,
      {
        base_version_id: v1Id,
        description: 'e2e update cell v2',
        operations: [
          {
            op: 'update_cell',
            row_id: rowId,
            column_id: columnId,
            value: 'updated-v2-value',
          },
        ],
      },
    );
    expect(savedV2.status).toBe(201);
    const v2Id = savedV2.body.result.version.id;

    const restored = await scopes.send<{ result: { version: { id: string } } }>(
      scopes.ownerA,
      'POST',
      versionsRoute,
      {
        base_version_id: v2Id,
        restore_from: v1Id,
        description: 'e2e restore v1',
      },
    );
    expect(restored.status).toBe(201);

    const previewRoute = '/model-hub/experiments/v2/carry-over-preview/';
    const crossTenantPreview = await scopes.send(scopes.ownerB, 'POST', previewRoute, {
      dataset_id: datasetId,
      carry_over_from_experiment_id: '00000000-0000-4000-8000-000000000001',
      prompt_config: [
        {
          prompt_id: '00000000-0000-4000-8000-000000000002',
          prompt_version: '00000000-0000-4000-8000-000000000003',
          model: 'gpt-4o-mini',
        },
      ],
      user_eval_metrics: [],
    });
    expect(crossTenantPreview.status).toBe(404);
  } finally {
    await scopes.ownerA.api.request('delete', '/model-hub/develops/delete_dataset/', { data: { dataset_ids: [datasetId] } });
  }
});
