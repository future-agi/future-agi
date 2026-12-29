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
from model_hub.models.experiments import ExperimentsTable
args = json.loads(os.environ["SEED_ARGS"])
ds = Dataset.no_workspace_objects.get(id=args["datasetId"], organization_id=args["organizationId"])
exp1 = ExperimentsTable.no_workspace_objects.create(
    dataset=ds,
    user_id=args["userId"],
    name="e2e-meta-run-" + args["suffix"],
    description="initial description",
    status=StatusType.RUNNING.value,
)
exp2 = ExperimentsTable.no_workspace_objects.create(
    dataset=ds,
    user_id=args["userId"],
    name="e2e-meta-done-" + args["suffix"],
    status=StatusType.COMPLETED.value,
)
print(json.dumps({
    "exp1Id": str(exp1.id),
    "exp2Id": str(exp2.id),
    "exp2Name": exp2.name,
    "runningStatus": StatusType.RUNNING.value,
    "cancelledStatus": StatusType.CANCELLED.value,
}))
`;

test('DATA-E2E-020: experiment metadata update and stop control enforce uniqueness, RBAC, and workspace tenancy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-020',
    area: 'datasets',
    userGoal: 'Update experiment name/description metadata without altering execution state and stop a running experiment while enforcing uniqueness, RBAC, and cross-tenant isolation.',
    steps: [
      'create a dataset in ownerA and seed one running experiment and one completed experiment in the owner workspace',
      'PUT /model-hub/experiments/v2/<exp1Id>/ as ownerA with updated name and description and verify persisted metadata and unchanged running status',
      'verify duplicate same-dataset rename returns 400, viewer write returns 403, and sibling workspace or other-org callers receive 404',
      'POST /model-hub/experiments/v2/<exp1Id>/stop/ as ownerA to transition status to Cancelled, verify cross-tenant 404 and completed-experiment 400 refusal, and clean up',
    ],
    backendChecks: [
      'model_hub_experimentstable row reflects updated name and description while preserving status prior to stop',
      'POST /stop/ persists Cancelled status on the running experiment and refuses cross-workspace/other-org callers with 404',
    ],
  }),
}, async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await scopes.ownerA.api.post<{ result: { dataset_id: string } }>(
    '/model-hub/develops/create-dataset-manually/',
    { dataset_name: `e2e-data20-${suffix}`, number_of_rows: 1, number_of_columns: 1 },
  );
  const datasetId = created.result.dataset_id;
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed experiments in ${container}`, [
    'exec',
    '-e',
    `SEED_ARGS=${JSON.stringify({ datasetId, organizationId: scopes.ownerA.organizationId, userId: scopes.ownerA.userId, suffix })}`,
    container,
    'sh',
    '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_SCRIPT}'`,
  ]);
  const { exp1Id, exp2Id, exp2Name, runningStatus, cancelledStatus } = JSON.parse(
    stdout.trim().split('\n').pop() ?? '',
  ) as {
    exp1Id: string;
    exp2Id: string;
    exp2Name: string;
    runningStatus: string;
    cancelledStatus: string;
  };
  const detailRoute = `/model-hub/experiments/v2/${exp1Id}/`;
  const stopRoute = `/model-hub/experiments/v2/${exp1Id}/stop/`;
  const completedStopRoute = `/model-hub/experiments/v2/${exp2Id}/stop/`;
  const renamed = `e2e-meta-renamed-${suffix}`;
  const updatedDescription = `Updated metadata ${suffix}`;

  try {
    const renamedResp = await scopes.send<{ result: { name: string; description: string } }>(
      scopes.ownerA,
      'PUT',
      detailRoute,
      { name: renamed, description: updatedDescription },
    );
    expect(renamedResp.status).toBe(200);
    expect(renamedResp.body.result.name).toBe(renamed);
    expect(renamedResp.body.result.description).toBe(updatedDescription);

    const metaRows = await probe.pg<{ name: string; description: string; status: string }>(
      'SELECT name, description, status FROM model_hub_experimentstable WHERE id = $1 AND NOT deleted',
      [exp1Id],
    );
    expect(metaRows).toEqual([
      { name: renamed, description: updatedDescription, status: runningStatus },
    ]);

    const dupResp = await scopes.send(scopes.ownerA, 'PUT', detailRoute, { name: exp2Name });
    expect(dupResp.status).toBe(400);

    expect((await scopes.send(scopes.viewer, 'PUT', detailRoute, { name: `viewer-${suffix}` })).status).toBe(403);
    expect(
      (await scopes.send(scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id), 'PUT', detailRoute, { name: `ws-${suffix}` })).status,
    ).toBe(404);
    expect((await scopes.send(scopes.ownerB, 'PUT', detailRoute, { name: `orgb-${suffix}` })).status).toBe(404);

    expect(
      (await scopes.send(scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id), 'POST', stopRoute, {})).status,
    ).toBe(404);
    expect((await scopes.send(scopes.ownerB, 'POST', stopRoute, {})).status).toBe(404);
    expect((await scopes.send(scopes.ownerA, 'POST', completedStopRoute, {})).status).toBe(400);

    const stopped = await scopes.send<{ result: { experiment_id: string; message: string; rows_in_flight: number } }>(
      scopes.ownerA,
      'POST',
      stopRoute,
      {},
    );
    expect(stopped.status).toBe(200);
    expect(stopped.body.result.experiment_id).toBe(exp1Id);
    expect(stopped.body.result.rows_in_flight).toBe(0);

    const afterStop = await probe.pg<{ status: string }>(
      'SELECT status FROM model_hub_experimentstable WHERE id = $1 AND NOT deleted',
      [exp1Id],
    );
    expect(afterStop).toEqual([{ status: cancelledStatus }]);
  } finally {
    await scopes.ownerA.api.request('delete', '/model-hub/develops/delete_dataset/', {
      data: { dataset_ids: [datasetId] },
    });
  }
});
