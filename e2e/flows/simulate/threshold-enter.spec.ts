import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box);
// workspace/workspaceTabs.constants.ts (the Evaluations tab, its label and a count badge).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
const EVALUATIONS_TAB = /^Evaluations/;
// frontend/src/api/simulate-environments/harnessEnvironments.js environmentPath.
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
// workspace/evals/evals.constants.js EVALS_COPY.thresholdLabel and passAt. The button and the field it opens share
// the label.
const thresholdLabel = (name: string) => `Pass threshold for ${name}`;
const passAt = (percent: number) => `pass ≥ ${percent}%`;
// futureagi/model_hub/models/evals_metric.py EvalTemplate.pass_threshold's default, which an added evaluation with no
// threshold of its own is judged by.
const DEFAULT_PERCENT = 50;
const TYPED_PERCENT = 80;

interface SelectedEval { id: string; name: string; required: boolean; pass_threshold: number }
interface EnvironmentDetail { overview: { name: string }; evaluations: { selected: SelectedEval[] } }

test(
  'SIM-E2E-139: a person types a new pass threshold for an evaluation, presses Enter, and it is saved',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-139',
      area: 'simulate',
      userGoal:
        'A person opens an environment\'s Evaluations tab, clicks an evaluation\'s pass threshold, types a new one and presses Enter: the field closes and the new threshold is saved, with no click elsewhere.',
      steps: [
        'seed a built environment with one minted evaluation on it (lib/simulate-seed.ts, seedHarnessEnvironment with chatCalls and chatEval)',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar, a search for the seeded name, its row, then its Evaluations tab',
        'click the evaluation\'s pass threshold, type 80 and press Enter',
      ],
      backendChecks: [
        'before the edit the environment detail lists exactly the minted evaluation under evaluations.selected, with pass_threshold 0.5',
        'after Enter simulate_eval_config.config holds pass_threshold 0.8 for the minted evaluation, and the environment detail serves 0.8 with required still false',
      ],
      browserChecks: [
        'the threshold reads "pass ≥ 50%" before; straight after Enter the field is gone and it reads "pass ≥ 80%"',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(8 * UI_READY);
    const evalName = `e2e-threshold-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
      chatCalls: [{ reply: 'I have issued your refund.', outcome: 'passed', eval: 'passed' }],
      chatEval: { name: evalName },
    });
    const configId = seed.evalConfigId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      evalName, organizationId: actor.organizationId, environmentId: seed.environmentId,
      runTestId: seed.runTestId, evalConfigId: configId,
    }) });

    const before = await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId));
    const envName = before.overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);
    expect(before.evaluations.selected).toEqual([
      expect.objectContaining({ id: configId, name: evalName, required: false, pass_threshold: DEFAULT_PERCENT / 100 }),
    ]);

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });
    await test.step('open the environments list', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('search for the environment and open it', async () => {
      await page.getByPlaceholder(ENV_SEARCH).fill(envName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: envName }).getByText(envName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    const threshold = page.getByRole('button', { name: thresholdLabel(evalName), exact: true });
    const field = page.getByRole('textbox', { name: thresholdLabel(evalName), exact: true });
    await test.step('open its Evaluations tab', async () => {
      await page.getByRole('tab', { name: EVALUATIONS_TAB }).click({ timeout: UI_READY });
      await expect(threshold).toHaveText(passAt(DEFAULT_PERCENT), { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('type a new threshold and press Enter', async () => {
      await threshold.click({ timeout: UI_READY });
      await field.fill(String(TYPED_PERCENT), { timeout: UI_READY });
      await field.press('Enter', { timeout: UI_READY });
      await expect(field).toHaveCount(0, { timeout: UI_READY });
      await expect(threshold).toHaveText(passAt(TYPED_PERCENT), { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const stored = await probe.pg<{ pass_threshold: string | null }>(
      `SELECT config ->> 'pass_threshold' AS pass_threshold
         FROM simulate_eval_config WHERE id = $1 AND deleted = false`, [configId]);
    expect(stored).toEqual([{ pass_threshold: String(TYPED_PERCENT / 100) }]);
    const after = await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId));
    expect(after.evaluations.selected).toEqual([
      expect.objectContaining({ id: configId, name: evalName, required: false, pass_threshold: TYPED_PERCENT / 100 }),
    ]);
  },
);
