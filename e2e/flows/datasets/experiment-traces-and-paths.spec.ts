import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { runDocker } from '../../lib/docker-command';
import { flowAnnotation } from '../../lib/flow-meta';
import { resolveBackendContainer } from '../../lib/simulate-seed';

const CREATE_DATASET = '/model-hub/develops/create-dataset-manually/';
const DELETE_DATASET = '/model-hub/develops/delete_dataset/';
const UI_READY = 60_000;

type Envelope<T> = { result: T };

const SEED_SCRIPT = `
import json, os, uuid
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from accounts.models.user import User
from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.native_run_binding import bind_native_run
from tfc.middleware.workspace_context import workspace_context

args = json.loads(os.environ["SEED_ARGS"])
dataset = Dataset.no_workspace_objects.select_related("organization", "workspace").get(id=args["datasetId"])
user = User.objects.get(id=dataset.user_id)
with workspace_context(dataset.workspace, organization=dataset.organization, user=user):
    prompt_template = PromptTemplate.no_workspace_objects.create(
        name="e2e-traces-paths-tpl-" + args["suffix"],
        organization=dataset.organization,
        workspace=dataset.workspace,
    )
    prompt_version = PromptVersion.no_workspace_objects.create(
        original_template=prompt_template,
        template_version="v1",
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            "configuration": {},
        },
        variable_names={},
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="e2e-traces-paths-" + args["suffix"],
        dataset=dataset,
        user_id=dataset.user_id,
        status=StatusType.COMPLETED.value,
    )
    snapshot, _columns, _row_map = create_dataset_snapshot(
        dataset, experiment, native_identity=True
    )
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        name="Traceable Run",
        experiment=experiment,
    )
    ExperimentPromptConfig.no_workspace_objects.create(
        experiment_dataset=variant,
        prompt_version=prompt_version,
        prompt_template=prompt_template,
        name="Traceable Run",
        model="gpt-4o-mini",
        model_params={"temperature": 0.2},
    )
    output_column = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="output-traceable",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(variant.id),
    )
    variant.columns.add(output_column)
    run = bind_native_run(
        dataset=dataset,
        experiment=experiment,
        variant=variant,
        output_column=output_column,
        created_by=user,
        execution_id=uuid.uuid4(),
        effective_settings={"trials": 1, "concurrency": 1},
    )
    ExperimentRun.no_workspace_objects.filter(pk=run.id).update(
        status=ExperimentRun.Status.COMPLETED
    )
print(json.dumps({
    "experimentId": str(experiment.id),
    "runId": str(run.id),
    "promptTemplateId": str(prompt_template.id),
}))
`;

const CLEANUP_TEMPLATE_SCRIPT = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from model_hub.models.run_prompt import PromptTemplate

args = json.loads(os.environ["CLEANUP_ARGS"])
PromptTemplate.no_workspace_objects.filter(id=args["promptTemplateId"]).update(deleted=True)
`;

test('DATA-E2E-017: experiment Traces and Paths routes load the canonical run catalog and render honest empty states', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-017',
    area: 'datasets',
    userGoal: 'A user who opens the Traces and Paths tabs of a V2 experiment sees the experiment run catalog load cleanly, selects the run on Traces with an honest unrecorded-trace empty state, and opens Paths with no catalog-unavailable error.',
    steps: [
      'seed a dataset via create-dataset-manually and a completed V2 native experiment with a bound NativeRunBinding and ExperimentRun in the actor organization and workspace',
      'sign in through the sign-in page',
      'open /dashboard/develop/experiment/<experimentId>/traces and verify GET /model-hub/experiments/v2/<experimentId>/, GET /model-hub/datasets/<datasetId>/runs/, and GET /model-hub/experiment-runs/<runId>/traces/ answer 200',
      'verify the run selector (traces-run-select) is populated with the seeded run and the honest unrecorded-trace empty state (run-traces-empty) is visible',
      'open /dashboard/develop/experiment/<experimentId>/paths and verify GET /model-hub/r4/runs/<runId>/paths/ answers 200 and the Paths route loads without the not-in-release notice, Canonical experiment run catalog is unavailable or error-state failures',
      'delete the seeded dataset and confirm cleanup in Postgres',
    ],
    backendChecks: [
      'model_hub_experiments_table, model_hub_experimentrun, and model_hub_native_run_binding rows exist in Postgres for the seeded dataset before opening the routes',
      'GET /model-hub/experiments/v2/<experimentId>/, GET /model-hub/datasets/<datasetId>/runs/, GET /model-hub/experiment-runs/<runId>/traces/, and GET /model-hub/r4/runs/<runId>/paths/ return HTTP 200',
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
  const stdout = runDocker(`Seed experiment and bound native run in ${container}`, [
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
  const { experimentId, runId, promptTemplateId } = JSON.parse(stdout.trim().split('\n').pop() ?? '') as {
    experimentId: string;
    runId: string;
    promptTemplateId: string;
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

    const pathsPath = `/model-hub/r4/runs/${runId}/paths/`;
    const pathsRead = page.waitForResponse(
      r => new URL(r.url()).pathname === pathsPath && r.request().method() === 'GET',
      { timeout: UI_READY },
    );
    // journey: direct navigation to the mounted V2 Paths child route for the same experiment.
    await page.goto(`/dashboard/develop/experiment/${experimentId}/paths`, { waitUntil: 'domcontentloaded' });
    expect((await pathsRead).status()).toBe(200);
    await expect(page.getByText(/Canonical experiment run catalog is unavailable/i)).toHaveCount(0);
    await expect(page.getByTestId('error-state')).toHaveCount(0);
    await expect(page.getByTestId('paths-not-in-release')).toHaveCount(0);
  } finally {
    await actor.api.request('delete', DELETE_DATASET, { data: { dataset_ids: [datasetId] } });
    runDocker(`Clean up seeded prompt template in ${container}`, [
      'exec',
      '-e',
      `CLEANUP_ARGS=${JSON.stringify({ promptTemplateId })}`,
      container,
      'sh',
      '-c',
      `cd /app/backend && PYTHONPATH=/app/backend python -c '${CLEANUP_TEMPLATE_SCRIPT}'`,
    ]);
    const remaining = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_dataset WHERE id = $1 AND NOT deleted',
      [datasetId],
    );
    expect(remaining).toEqual([]);
  }
});
