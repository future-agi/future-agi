import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const DELETE_DATASET = '/model-hub/develops/delete_dataset/';
const UI_READY = 60_000;

type Envelope<T> = { result: T };

const SEED_SCRIPT = `
import hashlib, json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.choices import StatusType
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentsTable

args = json.loads(os.environ["SEED_ARGS"])
dataset = Dataset.no_workspace_objects.get(id=args["datasetId"])
version = DatasetVersion.no_workspace_objects.create(
    dataset=dataset,
    organization_id=args["organizationId"],
    workspace_id=args["workspaceId"],
)
example = DatasetVersionItem.no_workspace_objects.create(
    dataset_version=version,
    input={"prompt": "hello"},
)
experiment = ExperimentsTable.no_workspace_objects.create(
    name="e2e-traces-paths-" + args["suffix"],
    dataset=dataset,
    user_id=dataset.user_id,
    status=StatusType.COMPLETED.value,
)
identities = [{"example_id": str(example.example_id), "trial_number": 1}]
plan_hash = hashlib.sha256(
    json.dumps(identities, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
).hexdigest()
run = ExperimentRun.no_workspace_objects.create(
    experiment=experiment,
    dataset_version=version,
    task_kind="prompt",
    status=ExperimentRun.Status.COMPLETED,
    metadata={
        "name": "Traceable Run",
        "_futureagi_run_write": {"plan": {"identities": identities, "plan_hash": plan_hash}},
    },
)
print(json.dumps({
    "experimentId": str(experiment.id),
    "runId": str(run.id),
}))
`;

test('DATA-E2E-013: experiment Traces and Paths routes load the canonical run catalog and render honest empty states', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-013',
    area: 'datasets',
    userGoal: 'A user who opens the Traces and Paths tabs of a V2 experiment sees the experiment run catalog load cleanly, selects the run on Traces with an honest unrecorded-trace empty state, and opens Paths with no catalog-unavailable error.',
    steps: [
      'seed a dataset via create-dataset-manually and a completed V2 experiment with a persisted ExperimentRun in the actor organization and workspace',
      'sign in through the sign-in page',
      'open /dashboard/develop/experiment/<experimentId>/traces and verify GET /model-hub/experiments/v2/<experimentId>/, GET /model-hub/datasets/<datasetId>/runs/, and GET /model-hub/experiment-runs/<runId>/traces/ answer 200',
      'verify the run selector (traces-run-select) is populated with the seeded run and the honest unrecorded-trace empty state (run-traces-empty) is visible',
      'open /dashboard/develop/experiment/<experimentId>/paths and verify the Paths route loads without Canonical experiment run catalog is unavailable or error-state failures',
      'delete the seeded dataset and confirm cleanup in Postgres',
    ],
    backendChecks: [
      'model_hub_experiments_table and model_hub_experimentrun rows exist in Postgres for the seeded dataset before opening the routes',
      'GET /model-hub/experiments/v2/<experimentId>/, GET /model-hub/datasets/<datasetId>/runs/, and GET /model-hub/experiment-runs/<runId>/traces/ return HTTP 200',
      'delete_dataset marks the seeded model_hub_dataset row deleted=true after the route checks',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const datasetName = `e2e-data13-tp-${suffix}`;

  const created = await actor.api.post<Envelope<{ dataset_id: string }>>(CREATE_DATASET, {
    dataset_name: datasetName,
    number_of_rows: 1,
    number_of_columns: 1,
  });
  const datasetId = created.result.dataset_id;
  const container = resolveBackendContainer();
  const stdout = runDocker(`Seed experiment and run in ${container}`, [
    'exec',
    '-e',
    `SEED_ARGS=${JSON.stringify({
      datasetId,
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      suffix,
    })}`,
    container,
    'sh',
    '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python -c '${SEED_SCRIPT}'`,
  ]);
  const { experimentId, runId } = JSON.parse(stdout.trim().split('\n').pop() ?? '') as {
    experimentId: string;
    runId: string;
  };

  try {
    const seededRuns = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_experimentrun WHERE id = $1 AND experiment_id = $2 AND NOT deleted',
      [runId, experimentId],
    );
    expect(seededRuns).toEqual([{ id: runId }]);

    await signInThroughPage(page, actor);

    const detailPath = `/model-hub/experiments/v2/${experimentId}/`;
    const runsPath = `/model-hub/datasets/${datasetId}/runs/`;
    const tracesPath = `/model-hub/experiment-runs/${runId}/traces/`;

    const detailRead = page.waitForResponse(
      r => new URL(r.url()).pathname === detailPath && r.request().method() === 'GET',
      { timeout: UI_READY },
    );
    const runsRead = page.waitForResponse(
      r => new URL(r.url()).pathname === runsPath && r.request().method() === 'GET',
      { timeout: UI_READY },
    );
    const tracesRead = page.waitForResponse(
      r => new URL(r.url()).pathname === tracesPath && r.request().method() === 'GET',
      { timeout: UI_READY },
    );

    // journey: direct navigation to the mounted V2 Traces child route for the seeded experiment.
    await page.goto(`/dashboard/develop/experiment/${experimentId}/traces`, { waitUntil: 'domcontentloaded' });
    expect((await detailRead).status()).toBe(200);
    expect((await runsRead).status()).toBe(200);
    expect((await tracesRead).status()).toBe(200);

    await expect(page.getByTestId('traces-run-select')).toHaveValue(runId, { timeout: UI_READY });
    await expect(page.getByTestId('run-traces-empty')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(/Canonical experiment run catalog is unavailable/i)).toHaveCount(0);

    // journey: direct navigation to the mounted V2 Paths child route for the same experiment.
    await page.goto(`/dashboard/develop/experiment/${experimentId}/paths`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByText(/Canonical experiment run catalog is unavailable/i)).toHaveCount(0);
    await expect(page.getByTestId('error-state')).toHaveCount(0);
  } finally {
    await actor.api.request('delete', DELETE_DATASET, { data: { dataset_ids: [datasetId] } });
    const remaining = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_dataset WHERE id = $1 AND NOT deleted',
      [datasetId],
    );
    expect(remaining).toEqual([]);
  }
});
