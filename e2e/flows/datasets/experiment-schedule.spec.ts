import { test, expect } from '../../lib/scope-actors';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const SEED_SCRIPT = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.dataset_snapshot import create_dataset_snapshot
args = json.loads(os.environ["SEED_ARGS"])
ds = Dataset.no_workspace_objects.get(id=args["datasetId"], organization_id=args["organizationId"])
def seed(name):
    return ExperimentsTable.no_workspace_objects.create(dataset=ds, user_id=args["userId"], name=name + args["suffix"])
exp = seed("e2e-sched-")
create_dataset_snapshot(ds, exp, native_identity=True)
newest = seed("e2e-sched-newest-")
print(json.dumps({"experimentId": str(exp.id), "newestOnlyId": str(newest.id)}))
`;

test('DATA-E2E-010: experiment schedule CRUD enforces RBAC and workspace tenancy', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-010',
    area: 'datasets',
    userGoal: 'Manage a dataset experiment schedule in the owner workspace while enforcing admin-only writes and cross-tenant 404 isolation.',
    steps: [
      'create a dataset in ownerA and seed an experiment that records its runs and one that keeps only its newest results',
      'GET and PUT /model-hub/experiments/v2/<experimentId>/schedule/ as ownerA to create and verify a daily timetable',
      'verify the experiment that keeps only its newest results is refused with the reason',
      'verify member read succeeds while member write returns 403, sibling workspace and other org return 404, and PUT frequency off deletes the schedule row',
    ],
    backendChecks: [
      'model_hub_experiment_schedule row exists after PUT daily and is removed after PUT frequency off',
      'emptyWorkspace and other-org callers receive 404 on both GET and PUT',
    ],
  }),
}, async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await scopes.ownerA.api.post<{ result: { dataset_id: string } }>(
    '/model-hub/develops/create-dataset-manually/',
    { dataset_name: `e2e-data7-${suffix}`, number_of_rows: 1, number_of_columns: 1 },
  );
  const datasetId = created.result.dataset_id;
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed experiment in ${container}`, [
    'exec',
    '-e',
    `SEED_ARGS=${JSON.stringify({ datasetId, organizationId: scopes.ownerA.organizationId, userId: scopes.ownerA.userId, suffix })}`,
    container,
    'sh',
    '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_SCRIPT}'`,
  ]);
  const { experimentId, newestOnlyId } = JSON.parse(stdout.trim().split('\n').pop() ?? '') as {
    experimentId: string; newestOnlyId: string;
  };
  const routeOf = (id: string) => `/model-hub/experiments/v2/${id}/schedule/`;
  const route = routeOf(experimentId);
  const payload = {
    frequency: 'daily', time: '07:30', weekday: 0, timezone: 'UTC',
    threshold: 1, notification_emails: ['owner@example.com'], webhook_url: 'https://hooks.example.com/services/T000/B000/e2e',
  };
  try {
    const initial = await scopes.send<{ result: { frequency: string } }>(scopes.ownerA, 'GET', route);
    expect(initial.status).toBe(200);
    expect(initial.body.result.frequency).toBe('off');

    const saved = await scopes.send<{ result: { frequency: string; threshold: number } }>(scopes.ownerA, 'PUT', route, payload);
    expect(saved.status).toBe(200);
    expect(saved.body.result.frequency).toBe('daily');

    const dbRows = await probe.pg<{ frequency: string }>(
      'SELECT frequency FROM model_hub_experiment_schedule WHERE experiment_id = $1 AND NOT deleted',
      [experimentId],
    );
    expect(dbRows).toEqual([{ frequency: 'daily' }]);

    // A run would replace the only results of an experiment that keeps no runs.
    const refused = await scopes.send(scopes.ownerA, 'PUT', routeOf(newestOnlyId), payload);
    expect(refused.status).toBe(400);
    expect(JSON.stringify(refused.body)).toContain('keeps only its newest results');

    expect((await scopes.send(scopes.member, 'GET', route)).status).toBe(200);
    expect((await scopes.send(scopes.member, 'PUT', route, { ...payload, threshold: 2 })).status).toBe(403);
    expect((await scopes.send(scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id), 'GET', route)).status).toBe(404);
    expect((await scopes.send(scopes.ownerB, 'PUT', route, payload)).status).toBe(404);

    const cleared = await scopes.send<{ result: { frequency: string } }>(scopes.ownerA, 'PUT', route, { frequency: 'off' });
    expect(cleared.status).toBe(200);
    expect(cleared.body.result.frequency).toBe('off');
    const afterClear = await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM model_hub_experiment_schedule WHERE experiment_id = $1 AND NOT deleted',
      [experimentId],
    );
    expect(afterClear[0].n).toBe('0');
  } finally {
    await scopes.ownerA.api.request('delete', '/model-hub/develops/delete_dataset/', { data: { dataset_ids: [datasetId] } });
  }
});
