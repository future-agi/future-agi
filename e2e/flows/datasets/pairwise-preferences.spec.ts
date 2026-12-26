import { test, expect } from '../../lib/scope-actors';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const SEED_SCRIPT = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem, ExperimentsTable

args = json.loads(os.environ["SEED_ARGS"])
suffix = args["suffix"]
ds = Dataset.no_workspace_objects.create(
    name=f"e2e-pw-{suffix}",
    organization_id=args["organizationId"],
    workspace_id=args["workspaceId"],
    column_order=[],
    column_config={},
)
ver = DatasetVersion.no_workspace_objects.create(
    dataset=ds,
    organization_id=args["organizationId"],
    workspace_id=args["workspaceId"],
)
ex = DatasetVersionItem.no_workspace_objects.create(dataset_version=ver, input={"q": "hi"})
exp = ExperimentsTable.no_workspace_objects.create(
    dataset=ds,
    user_id=args["userId"],
    name=f"e2e-pw-exp-{suffix}",
)
r1 = ExperimentRun.no_workspace_objects.create(
    dataset_version=ver,
    experiment=exp,
    task_kind="prompt",
    status="completed",
)
r2 = ExperimentRun.no_workspace_objects.create(
    dataset_version=ver,
    experiment=exp,
    task_kind="prompt",
    status="completed",
)
for r, o in ((r1, "A out"), (r2, "B out")):
    ExperimentRunItem.no_workspace_objects.create(
        run=r,
        example_id=ex.example_id,
        trial_number=1,
        status="completed",
        output=o,
    )
print(
    json.dumps(
        {
            "datasetId": str(ds.id),
            "experimentId": str(exp.id),
            "runA": str(r1.id),
            "runB": str(r2.id),
            "exampleId": str(ex.example_id),
        }
    )
)
`;

test('DATA-E2E-009: record pairwise preference and verify workspace tenancy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-009',
    area: 'datasets',
    userGoal: 'Record and summarize a human pairwise preference in the owner workspace while refusing viewers and cross-workspace or cross-org callers.',
    steps: [
      'seed an experiment with two completed comparable runs and an immutable dataset example in ownerA',
      'POST /model-hub/experiments/v2/<experimentId>/pairwise/ and GET .../pairwise/summary/ as ownerA',
      'verify viewer write returns 403 and sibling workspace or ownerB summary read returns 404',
    ],
    backendChecks: [
      'model_hub_pairwisepreference stores winner A scoped to the ownerA experiment',
      'cross-tenant callers receive 404 without disclosing preference counts',
    ],
  }),
}, async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed pairwise fixture in ${container}`, [
    'exec', '-e',
    `SEED_ARGS=${JSON.stringify({ organizationId: scopes.ownerA.organizationId, workspaceId: scopes.ownerA.workspaceId, userId: scopes.ownerA.userId, suffix })}`,
    container, 'sh', '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_SCRIPT}'`,
  ]);
  const seeded = JSON.parse(stdout.trim().split('\n').pop() ?? '') as {
    datasetId: string; experimentId: string; runA: string; runB: string; exampleId: string;
  };
  const postUrl = `/model-hub/experiments/v2/${seeded.experimentId}/pairwise/`;
  const sumUrl = `/model-hub/experiments/v2/${seeded.experimentId}/pairwise/summary/?run_a=${seeded.runA}&run_b=${seeded.runB}`;
  try {
    // A saved preference answers 204 with no body, so read it through the ApiClient
    // (scopes.send parses every body as JSON).
    const res = await scopes.ownerA.api.request('post', postUrl, {
      data: { run_a: seeded.runA, run_b: seeded.runB, row_id: seeded.exampleId, winner: 'a' },
    });
    expect(res.status).toBe(204);

    const sum = await scopes.send<{ a_wins: number; b_wins: number; ties: number; rows_reviewed: number }>(
      scopes.ownerA, 'GET', sumUrl,
    );
    expect(sum.status).toBe(200);
    expect(sum.body.a_wins).toBe(1);
    expect(sum.body.rows_reviewed).toBe(1);

    expect((await scopes.send(scopes.viewer, 'POST', postUrl, {
      run_a: seeded.runA, run_b: seeded.runB, row_id: seeded.exampleId, winner: 'b',
    })).status).toBe(403);
    expect((await scopes.send(scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id), 'GET', sumUrl)).status).toBe(404);
    expect((await scopes.send(scopes.ownerB, 'GET', sumUrl)).status).toBe(404);

    const rows = await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM model_hub_pairwisepreference WHERE experiment_id = $1 AND winner = $2',
      [seeded.experimentId, 'a'],
    );
    expect(rows[0].n).toBe('1');
  } finally {
    await scopes.ownerA.api.request('delete', '/model-hub/develops/delete_dataset/', { data: { dataset_ids: [seeded.datasetId] } });
  }
});
