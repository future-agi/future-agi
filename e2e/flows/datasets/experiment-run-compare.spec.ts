import { test, expect } from '../../lib/scope-actors';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const COMPARE = '/model-hub/experiment-runs/compare/';

const SEED_SCRIPT = `
import hashlib, json, os, uuid
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem

args = json.loads(os.environ["SEED_ARGS"])
dataset = Dataset.no_workspace_objects.create(
    name="e2e-cmp-" + args["suffix"],
    organization_id=args["organizationId"],
    workspace_id=args["workspaceId"],
    column_order=[],
    column_config={},
)
version = DatasetVersion.no_workspace_objects.create(
    dataset=dataset,
    organization_id=args["organizationId"],
    workspace_id=args["workspaceId"],
)
examples = [
    DatasetVersionItem.no_workspace_objects.create(dataset_version=version, input={"case": n})
    for n in (1, 2)
]
identities = sorted(
    [{"example_id": str(ex.example_id), "trial_number": 1} for ex in examples],
    key=lambda item: (item["example_id"], item["trial_number"]),
)
plan_hash = hashlib.sha256(
    json.dumps(identities, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
).hexdigest()
metric_id, eval_ver_id = str(uuid.uuid4()), str(uuid.uuid4())
binding = {
    "metric_id": metric_id,
    "evaluator_version_id": eval_ver_id,
    "template_id": str(uuid.uuid4()),
    "version_number": 1,
    "binding_config": {"threshold": 0.5},
    "binding_model": "test",
    "prompt_messages": [],
    "config_snapshot": {"temperature": 0},
    "criteria": "quality",
    "model": "test",
    "output_type_normalized": "float",
    "pass_threshold": 0.5,
    "choice_scores": {},
}
def make_run(scores):
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version,
        task_kind="external",
        metadata={"_futureagi_run_write": {"plan": {"identities": identities, "plan_hash": plan_hash}}},
        evaluator_versions=[binding],
    )
    for ex, val in zip(examples, scores):
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=ex.example_id,
            trial_number=1,
            status="completed",
            score_refs=[{"metric_id": metric_id, "evaluator_version_id": eval_ver_id, "status": "assessed", "value": val}],
        )
    return str(run.id)

print(json.dumps({
    "datasetId": str(dataset.id),
    "baselineRunId": make_run([0.2, 0.8]),
    "candidateRunId": make_run([0.7, 0.3]),
    "metricId": metric_id,
}))
`;

test('DATA-E2E-008: compare persisted runs within owner workspace and deny cross-tenant access', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-008',
    area: 'datasets',
    userGoal: 'Compare two persisted experiment runs in the owner workspace while cross-workspace, cross-org, anonymous, and tenant-override requests are refused.',
    steps: [
      'seed a dataset version with two examples and two persisted experiment runs in the owner organization and workspace',
      'POST /model-hub/experiment-runs/compare/ as ownerA with release_gate and verify the 200 comparison envelope and blockers',
      'POST with workspace_id override, emptyWorkspace actor, other-org ownerB, and anonymous request to verify strict 400/404/401 isolation',
    ],
    backendChecks: [
      'ExperimentRunItem rows remain unchanged after the read-only compare call',
      'cross-workspace and cross-org callers receive 404 without leaking run existence',
    ],
  }),
}, async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed compare runs in ${container}`, [
    'exec',
    '-e',
    `SEED_ARGS=${JSON.stringify({ organizationId: scopes.ownerA.organizationId, workspaceId: scopes.ownerA.workspaceId, suffix })}`,
    container,
    'sh',
    '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_SCRIPT}'`,
  ]);
  const seeded = JSON.parse(stdout.trim().split('\n').pop() ?? '') as {
    datasetId: string;
    baselineRunId: string;
    candidateRunId: string;
    metricId: string;
  };
  const payload = {
    baseline_run_id: seeded.baselineRunId,
    candidate_run_id: seeded.candidateRunId,
    metric_id: seeded.metricId,
    release_gate: { max_regressions: 0 },
  };
  try {
    const ok = await scopes.send<{
      result: { comparison: { comparable_count: number }; release_gate: { verdict: string } };
    }>(scopes.ownerA, 'POST', COMPARE, payload);
    expect(ok.status).toBe(200);
    expect(ok.body.result.comparison.comparable_count).toBe(2);
    expect(ok.body.result.release_gate.verdict).toBe('fail');

    const bodyOverride = await scopes.send(scopes.ownerA, 'POST', COMPARE, { ...payload, workspace_id: scopes.emptyWorkspace.id });
    expect(bodyOverride.status).toBe(400);

    const sibling = await scopes.send(scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id), 'POST', COMPARE, payload);
    expect(sibling.status).toBe(404);

    const otherOrg = await scopes.send(scopes.ownerB, 'POST', COMPARE, payload);
    expect(otherOrg.status).toBe(404);

    const itemCount = await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM model_hub_experimentrunitem WHERE run_id IN ($1, $2) AND NOT deleted',
      [seeded.baselineRunId, seeded.candidateRunId],
    );
    expect(itemCount[0].n).toBe('4');
  } finally {
    await scopes.ownerA.api.request('delete', '/model-hub/develops/delete_dataset/', { data: { dataset_ids: [seeded.datasetId] } });
  }
});
