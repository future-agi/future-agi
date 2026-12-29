import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';
import { seedEnvironment } from '../../lib/environment-seed';

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the Simulate menu's "RL training" item)
// and routes/paths.js paths.dashboard.simulate.rlTraining.
const NAV_RL_TRAINING = 'RL training';
const RL_TRAINING_PATH = '/dashboard/simulate/rl-training';
// pages/dashboard/simulate/RlTraining.tsx <Helmet> title.
const PAGE_TITLE = 'RL training | Future AGI';
// sections/simulate/rl-training/rlTraining.constants.js RL_TRAINING_COPY: the header, the table's
// aria-label (title), and the row an environment with no run keeps (setupFor, noRuns of notLocked).
const HEADING = 'RL training';
// sections/simulate/rl-training/RlTrainingPage.jsx, the page's root.
const RL_PAGE = 'rl-training-page';
const SUBTITLE = 'Every training run across your environments.';
const setupFor = (name: string) => `Set up RL training for ${name}`;
const NO_RUNS_NOT_LOCKED = 'No runs yet · Not locked';
// frontend/src/utils/axios.js endpoints.rlTraining.workspaceRuns, read by api/rl-training/trainingRuns.js
// useWorkspaceRuns with { page, page_size }; RL_TRAINING_PAGE_SIZE is 25.
const WORKSPACE_RUNS = '/simulate/api/rl-ui/workspace/runs/';
const PAGE_SIZE = 25;

// futureagi/simulate/serializers/rl_ui.py RlUiWorkspaceRunRowSerializer.
interface RunRow { environment_id: string | null; suite_release_id: string | null; environment_name: string; active_lock: unknown; environment_run_count: number; run: unknown }
interface RunPage { count: number; results: RunRow[] }

const isRunsRead = (response: Response) =>
  response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith(WORKSPACE_RUNS);

test(
  'SIM-E2E-105: a person opens RL training from the Simulate menu and finds their built environment waiting for its first run',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-105',
      area: 'simulate',
      userGoal:
        'A person with a built environment that has never been locked opens RL training from the Simulate menu and sees that environment listed with no runs yet, as the start of setting up training on it',
      steps: [
        'seed a built environment with a minted name (lib/environment-seed.ts)',
        'sign in through the sign-in page',
        'press RL training in the Simulate menu',
        'read the page header and the environment\'s rows in the RL training table',
      ],
      backendChecks: [
        'GET /simulate/api/rl-ui/workspace/runs/ (page 1, page_size 25, as the page reads it) lists the seeded environment once, with its name, no active lock and no run',
        'the page\'s own read of /simulate/api/rl-ui/workspace/runs/ answers 200',
      ],
      browserChecks: [
        'the RL training menu item lands on exactly /dashboard/simulate/rl-training, titled "RL training | Future AGI"',
        'the header reads "RL training" and "Every training run across your environments."',
        'the RL training table has the seeded environment\'s group row, whose link text is exactly its name',
        'its next-step row, "Set up RL training for <name>", reads exactly "No runs yet · Not locked"',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // Sign-in 2 × UI_READY, the menu and header 2 × UI_READY, the table rows UI_READY = 300 s, plus 60 s for
    // the seed and the API read, which carry no budget of their own.
    test.setTimeout(360_000);
    const name = `e2e-sim105-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      environmentId: environment.environmentId,
    }) });

    // Check 1: the list the page reads has the seeded environment, never locked and with no run.
    const runs = await actor.api.get<RunPage>(WORKSPACE_RUNS, { page: 1, page_size: PAGE_SIZE });
    await testInfo.attach('workspace-runs', { contentType: 'application/json', body: JSON.stringify(runs) });
    expect(runs.results.filter((row) => row.environment_id === environment.environmentId)).toEqual([{
      environment_id: environment.environmentId, suite_release_id: null, environment_name: name, active_lock: null,
      environment_run_count: 0, run: null,
    }]);

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const read = page.waitForResponse(isRunsRead, { timeout: 2 * UI_READY });
    await test.step('open RL training from the Simulate menu', async () => {
      await page.getByRole('link', { name: NAV_RL_TRAINING, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(exactPath(RL_TRAINING_PATH), { timeout: UI_READY });
      await expect(page).toHaveTitle(PAGE_TITLE, { timeout: UI_READY });
      const rlPage = page.getByTestId(RL_PAGE);
      await expect(rlPage.getByRole('heading', { level: 1 })).toHaveText(HEADING, { timeout: UI_READY });
      await expect(rlPage.getByText(SUBTITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    // Check 2.
    expect((await read).status()).toBe(200);

    await test.step('the seeded environment waits for its first run', async () => {
      const table = page.getByRole('table', { name: HEADING });
      await expect(table.getByTestId(`rl-group-${environment.environmentId}`).getByRole('link'))
        .toHaveText(name, { timeout: UI_READY });
      await expect(table.getByRole('row', { name: setupFor(name), exact: true }))
        .toHaveText(NO_RUNS_NOT_LOCKED, { timeout: UI_READY });
    }, { timeout: UI_READY });
  },
);
