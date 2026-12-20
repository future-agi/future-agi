import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

interface CreatedEvalResponse {
  status: boolean;
  result: { id: string; name: string; version?: string };
}

interface ExportedEvaluatorDoc {
  format: string;
  name: string;
  description: string;
  kind: string;
  config: Record<string, unknown>;
}

interface JuryDefinitionResponse {
  result: {
    seats: {
      id: string;
      kind: 'eval' | 'check';
      child_id?: string;
      check_key?: string;
      weight: number;
    }[];
  };
}

test('EVAL-E2E-028: portable evaluator export/import, composite jury config/report, agreement, and impact preview enforce workspace tenancy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-028',
    area: 'evals',
    userGoal: 'Export and import a portable evaluator document with automatic name disambiguation, configure and read versioned composite jury seats and reports, read agreement/preview endpoints, and enforce cross-workspace and cross-org 404 isolation.',
    steps: [
      'create a portable code evaluator in ownerA workspace via POST /model-hub/eval-templates/create-v2/',
      'export the evaluator via GET /model-hub/eval-templates/<id>/export/ and re-import it via POST /model-hub/eval-templates/import/ verifying automatic -imported name disambiguation',
      'create a composite evaluator over the two templates, save a multi-seat jury via PUT /model-hub/eval-templates/<compId>/composite/jury/config/, and read back jury config, jury report, and agreement endpoints',
      'verify sibling workspace and distinct organization callers receive 404 across export, jury config GET/PUT, jury report, agreement, improve, and version preview routes, then clean up',
    ],
    backendChecks: [
      'imported evaluator persists in model_hub_evaltemplate and model_hub_eval_template_version under ownerA organization and workspace without leaking source ids',
      'PUT /composite/jury/config/ creates a new default version in model_hub_eval_template_version snapshotting the jury seats and refuses cross-workspace/other-org callers with 404',
    ],
  }),
}, async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const baseName = `e2e-eval28-code-${suffix}`;
  const compName = `e2e-eval28-comp-${suffix}`;
  const createdIds: string[] = [];

  try {
    const created1 = await scopes.send<CreatedEvalResponse>(
      scopes.ownerA,
      'POST',
      '/model-hub/eval-templates/create-v2/',
      {
        name: baseName,
        description: 'Portable code evaluator',
        eval_type: 'code',
        code: 'def evaluate(output):\n    return True\n',
        code_language: 'python',
        output_type: 'pass_fail',
        pass_threshold: 0.5,
      },
    );
    expect([200, 201]).toContain(created1.status);
    const child1Id = created1.body.result.id;
    createdIds.push(child1Id);

    const exported = await scopes.send<{ status: boolean; result: ExportedEvaluatorDoc }>(
      scopes.ownerA,
      'GET',
      `/model-hub/eval-templates/${child1Id}/export/`,
    );
    expect(exported.status).toBe(200);
    expect(exported.body.result.format).toBe('futureagi-evaluator/1');
    expect(exported.body.result.name).toBe(baseName);
    expect(exported.body.result.kind).toBe('code');
    expect(exported.body.result).not.toHaveProperty('organization');
    expect(exported.body.result).not.toHaveProperty('workspace');

    const imported = await scopes.send<CreatedEvalResponse>(
      scopes.ownerA,
      'POST',
      '/model-hub/eval-templates/import/',
      exported.body.result,
    );
    expect(imported.status).toBe(200);
    expect(imported.body.result.name).toBe(`${baseName}-imported`);
    const child2Id = imported.body.result.id;
    createdIds.push(child2Id);

    const importedRows = await probe.pg<{ name: string; organization_id: string; workspace_id: string }>(
      'SELECT name, organization_id::text, workspace_id::text FROM model_hub_evaltemplate WHERE id = $1 AND NOT deleted',
      [child2Id],
    );
    expect(importedRows).toEqual([
      {
        name: `${baseName}-imported`,
        organization_id: scopes.ownerA.organizationId,
        workspace_id: scopes.ownerA.workspaceId,
      },
    ]);

    const compCreated = await scopes.send<CreatedEvalResponse>(
      scopes.ownerA,
      'POST',
      '/model-hub/eval-templates/create-composite/',
      {
        name: compName,
        description: 'Composite with jury',
        child_template_ids: [child1Id, child2Id],
        aggregation_enabled: true,
        aggregation_function: 'weighted_avg',
      },
    );
    expect([200, 201]).toContain(compCreated.status);
    const compId = compCreated.body.result.id;
    createdIds.unshift(compId);

    const juryPayload = {
      seats: [
        { id: 'seat-code-1', kind: 'eval', child_id: child1Id, weight: 1.0 },
        { id: 'seat-check-1', kind: 'check', check_key: 'schema_valid', weight: 0.5 },
      ],
    };

    const putJury = await scopes.send<JuryDefinitionResponse>(
      scopes.ownerA,
      'PUT',
      `/model-hub/eval-templates/${compId}/composite/jury/config/`,
      juryPayload,
    );
    expect(putJury.status).toBe(200);
    expect(putJury.body.result.seats).toHaveLength(2);

    const verRows = await probe.pg<{ is_default: boolean; seat_count: number }>(
      `SELECT is_default, jsonb_array_length(config_snapshot->'jury'->'seats') AS seat_count
       FROM model_hub_eval_template_version
       WHERE eval_template_id = $1 AND is_default AND NOT deleted`,
      [compId],
    );
    expect(verRows).toEqual([{ is_default: true, seat_count: 2 }]);

    const getJury = await scopes.send<JuryDefinitionResponse>(
      scopes.ownerA,
      'GET',
      `/model-hub/eval-templates/${compId}/composite/jury/config/`,
    );
    expect(getJury.status).toBe(200);
    expect(getJury.body.result.seats).toHaveLength(2);

    const juryReport = await scopes.send(
      scopes.ownerA,
      'GET',
      `/model-hub/eval-templates/${compId}/composite/jury/`,
    );
    expect(juryReport.status).toBe(200);

    const agreement = await scopes.send(
      scopes.ownerA,
      'GET',
      `/model-hub/eval-templates/${child1Id}/agreement/`,
    );
    expect(agreement.status).toBe(200);

    const siblingWsActor = scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id);
    for (const outsider of [siblingWsActor, scopes.ownerB]) {
      expect((await scopes.send(outsider, 'GET', `/model-hub/eval-templates/${child1Id}/export/`)).status).toBe(404);
      expect((await scopes.send(outsider, 'GET', `/model-hub/eval-templates/${compId}/composite/jury/config/`)).status).toBe(404);
      expect((await scopes.send(outsider, 'PUT', `/model-hub/eval-templates/${compId}/composite/jury/config/`, juryPayload)).status).toBe(404);
      expect((await scopes.send(outsider, 'GET', `/model-hub/eval-templates/${compId}/composite/jury/`)).status).toBe(404);
      expect((await scopes.send(outsider, 'GET', `/model-hub/eval-templates/${child1Id}/agreement/`)).status).toBe(404);
      expect(
        (await scopes.send(outsider, 'POST', `/model-hub/eval-templates/${child1Id}/improve/`, {
          source_key: `${randomUUID()}:${randomUUID()}`,
          draft_share: 50,
          seed: 'tenancy-seed',
        })).status,
      ).toBe(404);
      expect(
        (await scopes.send(outsider, 'GET', `/model-hub/eval-templates/${child1Id}/versions/1/preview/?run_id=${randomUUID()}`)).status,
      ).toBe(404);
    }
  } finally {
    if (createdIds.length > 0) {
      await scopes.send(scopes.ownerA, 'POST', '/model-hub/eval-templates/bulk-delete/', {
        template_ids: createdIds,
      });
    }
  }
});
