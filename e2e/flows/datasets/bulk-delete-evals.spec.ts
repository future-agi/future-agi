import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/scope-actors';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const SEED_SCRIPT = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
args = json.loads(os.environ["SEED_ARGS"])
ds = Dataset.no_workspace_objects.get(id=args["datasetId"], organization_id=args["organizationId"])
tpl = EvalTemplate.no_workspace_objects.create(
    name="e2e-bulk-del-tpl-" + args["suffix"],
    organization=ds.organization,
    workspace=ds.workspace,
    config={"required_keys": ["output"]},
    eval_type="llm",
)
m1 = UserEvalMetric.no_workspace_objects.create(
    name="e2e-bulk-del-a-" + args["suffix"],
    dataset=ds,
    organization=ds.organization,
    workspace=ds.workspace,
    template=tpl,
    status=StatusType.COMPLETED.value,
    config={},
)
m2 = UserEvalMetric.no_workspace_objects.create(
    name="e2e-bulk-del-b-" + args["suffix"],
    dataset=ds,
    organization=ds.organization,
    workspace=ds.workspace,
    template=tpl,
    status=StatusType.COMPLETED.value,
    config={},
)
print(json.dumps({"evalA": str(m1.id), "evalB": str(m2.id)}))
`;

test('DATA-E2E-018: bulk-delete dataset evaluations in one request with partial-failure reporting and tenant isolation', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-018',
    area: 'datasets',
    userGoal: 'Bulk-delete multiple dataset evaluations in a single request while reporting missing IDs and enforcing workspace/organization tenancy.',
    steps: [
      'create a dataset in ownerA and seed two dataset evaluation metrics in the owner organization and workspace',
      'verify other-org caller (ownerB) receives 404 on POST /model-hub/develops/<datasetId>/bulk_delete_user_evals/',
      'verify same-org other-workspace caller receives 404 on POST /model-hub/develops/<datasetId>/bulk_delete_user_evals/',
      'POST /model-hub/develops/<datasetId>/bulk_delete_user_evals/ as ownerA with both seeded eval IDs plus one nonexistent UUID',
      'verify deleted_ids contains both seeded IDs and failed reports the missing UUID',
    ],
    backendChecks: [
      'both seeded UserEvalMetric rows are soft-deleted in one batched request',
      'missing UUID is reported in result.failed without aborting valid deletions',
      'cross-org and cross-workspace callers receive 404',
    ],
  }),
}, async ({ scopeActors: scopes }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await scopes.ownerA.api.post<{ result: { dataset_id: string } }>(
    '/model-hub/develops/create-dataset-manually/',
    { dataset_name: `e2e-bulk-del-${suffix}`, number_of_rows: 1, number_of_columns: 1 },
  );
  const datasetId = created.result.dataset_id;
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed eval metrics in ${container}`, [
    'exec',
    '-e',
    `SEED_ARGS=${JSON.stringify({ datasetId, organizationId: scopes.ownerA.organizationId, suffix })}`,
    container,
    'sh',
    '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_SCRIPT}'`,
  ]);
  const { evalA, evalB } = JSON.parse(stdout.trim().split('\n').pop() ?? '') as {
    evalA: string;
    evalB: string;
  };
  const missingId = randomUUID();
  const route = `/model-hub/develops/${datasetId}/bulk_delete_user_evals/`;

  const crossOrg = await scopes.send(scopes.ownerB, 'POST', route, {
    eval_ids: [evalA],
    delete_column: true,
  });
  expect(crossOrg.status).toBe(404);

  const otherWsActor = scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id);
  const crossWs = await scopes.send(otherWsActor, 'POST', route, {
    eval_ids: [evalA],
    delete_column: true,
  });
  expect(crossWs.status).toBe(404);

  const res = await scopes.send<{
    result: { deleted_ids: string[]; failed: Array<{ id: string; error: string }> };
  }>(scopes.ownerA, 'POST', route, {
    eval_ids: [evalA, evalB, missingId],
    delete_column: true,
  });
  expect(res.status).toBe(200);
  expect(res.body.result.deleted_ids).toEqual([evalA, evalB]);
  expect(res.body.result.failed).toEqual([{ id: missingId, error: 'Eval not found' }]);
});
