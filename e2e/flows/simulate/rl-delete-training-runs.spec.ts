import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { publishLockForTraining } from './rl-weighted-reward.seed';

const UI_READY = 60_000;
const SCENARIOS_PER_TAG = 6;

const RL_TRAINING_PATH = '/dashboard/simulate/rl-training';
const WORKSPACE_RUNS = '/simulate/api/rl-ui/workspace/runs/';
const DELETE_RUNS = `${WORKSPACE_RUNS}delete/`;
const TRAINER_API = `${E2E.apiUrl}/simulate/api/rl/v1`;
const CREATE_SESSION = `${TRAINER_API}/create_session`;
const FINISH_RUN = `${TRAINER_API}/training_runs/finish`;
const MINT_KEY = '/accounts/key/generate_secret_key/';
const lockPath = (environmentId: string) => `/simulate/api/harness-environments/${environmentId}/versions/lock/`;

const TABLE = 'RL training';
const SEARCH = 'Search by run or environment';
const SELECT_PAGE = 'Select all runs on this page';
const DELETABLE_ONLY = 'Delete 2';
const CONFIRM_TITLE = 'Delete 2 runs?';
const RUNNING_STAYS = "The other selected run can't be deleted, so it stays.";
const DONE = '2 runs deleted';

interface MintedKey { result: { key_id: string; api_key: string; secret_key: string } }
interface RunPage { count: number; results: { environment_id: string | null; run: { name: string; state: string } | null }[] }

const isDelete = (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(DELETE_RUNS);

test(
  'SIM-E2E-132: a person selects their training runs on the RL training page and deletes the finished ones, and the run still training stays',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-132',
      area: 'simulate',
      userGoal:
        'A person clearing out old training runs searches for them on the RL training page, selects all of them and deletes the finished ones in one go, without losing the run their trainer is still sending',
      steps: [
        'seed a built environment, lock its default versions and publish the lock as sealed releases',
        'mint a personal key and, as the trainer, open a session for each of three named runs, then finish two of them',
        'open RL training',
        'search for the runs by their shared name',
        'select every run on the page and press Delete 2',
        'confirm the delete',
      ],
      backendChecks: [
        'GET /simulate/api/rl-ui/workspace/runs/ lists the three runs, two finished and one running',
        'the page\'s POST to /simulate/api/rl-ui/workspace/runs/delete/ answers 200 with 2 deleted',
        'simulate_rl_training_run keeps all three rows and marks only the two finished ones deleted',
        'GET /simulate/api/rl-ui/workspace/runs/ then lists only the running run',
      ],
      browserChecks: [
        'searching by the shared name leaves exactly the three runs in the table',
        'with all three selected the button reads "Delete 2", and the dialog says the running one stays',
        'after the delete the page says "2 runs deleted" and the table holds exactly the running run',
      ],
    }),
  },
  async ({ page, actor, probe, request }, testInfo) => {
    test.setTimeout(480_000);
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      refunds: SCENARIOS_PER_TAG, lookups: SCENARIOS_PER_TAG,
    });
    const locked = await actor.api.request('post', lockPath(seed.environmentId), {
      data: { environment_version_id: seed.environmentVersionId, suite_version_id: seed.suiteVersionId },
    });
    expect(locked.status).toBe(200);

    const prefix = `e2e-sim132-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const releaseName = prefix.replaceAll('-', '_');
    publishLockForTraining({ organizationId: actor.organizationId, environmentId: seed.environmentId, releaseName });
    const key = (await actor.api.post<MintedKey>(MINT_KEY, { key_name: `${prefix}-key` })).result;
    const trainer = { 'X-API-Key': `${key.api_key}:${key.secret_key}`, 'X-Deployment': releaseName };

    const firstFinished = `${prefix}-first`;
    const secondFinished = `${prefix}-second`;
    const stillTraining = `${prefix}-training`;
    const finished = [firstFinished, secondFinished];
    for (const name of [...finished, stillTraining]) {
      const opened = await request.post(CREATE_SESSION, {
        headers: { ...trainer, Accept: 'text/event-stream', 'X-FI-Training-Run': name },
      });
      expect(opened.status(), await opened.text()).toBe(200);
    }
    for (const name of finished) {
      const ended = await request.post(FINISH_RUN, {
        headers: trainer, data: { training_run: name, env_name: releaseName },
      });
      expect(ended.status(), await ended.text()).toBe(200);
    }
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      environmentId: seed.environmentId, releaseName, keyId: key.key_id, runs: [...finished, stillTraining],
    }) });

    const listedRuns = async () => {
      const list = await actor.api.get<RunPage>(WORKSPACE_RUNS, { page: 1, page_size: 25, search: prefix });
      return list.results
        .flatMap(({ environment_id, run }) => (run ? [{ environment_id, name: run.name, state: run.state }] : []))
        .sort((a, b) => a.name.localeCompare(b.name));
    };
    const runOf = (name: string, state: string) => ({ environment_id: seed.environmentId, name, state });
    expect(await listedRuns()).toEqual([
      runOf(firstFinished, 'finished'), runOf(secondFinished, 'finished'), runOf(stillTraining, 'running'),
    ]);

    await page.goto(RL_TRAINING_PATH, { waitUntil: 'domcontentloaded', timeout: UI_READY });

    const table = page.getByRole('table', { name: TABLE });
    const runRows = table.getByRole('row', { name: /^Open / });
    await test.step('search for the runs and select all of them', async () => {
      await page.getByRole('textbox', { name: SEARCH }).fill(prefix, { timeout: UI_READY });
      await expect(runRows).toHaveCount(3, { timeout: UI_READY });
      for (const name of [...finished, stillTraining])
        await expect(table.getByRole('row', { name: `Open ${name}`, exact: true })).toBeVisible({ timeout: UI_READY });
      await table.getByRole('checkbox', { name: SELECT_PAGE }).check({ timeout: UI_READY });
      await expect(page.getByText('3 runs selected', { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    await test.step('delete the finished runs', async () => {
      await page.getByRole('button', { name: DELETABLE_ONLY, exact: true }).click({ timeout: UI_READY });
      const dialog = page.getByRole('dialog');
      await expect(dialog.getByRole('heading', { name: CONFIRM_TITLE })).toBeVisible({ timeout: UI_READY });
      await expect(dialog.getByText(RUNNING_STAYS)).toBeVisible({ timeout: UI_READY });
      const answered = page.waitForResponse(isDelete, { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Delete', exact: true }).click({ timeout: UI_READY });
      const response = await answered;
      expect(response.status()).toBe(200);
      expect(await response.json()).toMatchObject({ deleted: 2 });
      await expect(page.getByText(DONE, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    await expect(runRows).toHaveCount(1, { timeout: UI_READY });
    await expect(runRows).toHaveAccessibleName(`Open ${stillTraining}`, { timeout: UI_READY });

    const kept = await probe.pg<{ name: string; deleted: boolean }>(
      'SELECT name, deleted FROM simulate_rl_training_run WHERE environment_id = $1 ORDER BY name', [seed.environmentId]);
    expect(kept).toEqual([
      { name: firstFinished, deleted: true },
      { name: secondFinished, deleted: true },
      { name: stillTraining, deleted: false },
    ]);
    expect(await listedRuns()).toEqual([runOf(stillTraining, 'running')]);
  },
);
