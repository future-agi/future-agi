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
// futureagi/model_hub/urls.py and futureagi/simulate/urls.py; the requirement route is eval_requirement in
// futureagi/simulate/views/harness_environment.py.
const TEMPLATES = '/model-hub/eval-templates/';
const addEvals = (runTest: string) => `/simulate/run-tests/${runTest}/eval-configs/`;
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
const requirement = (env: string, config: string) => `${environmentDetail(env)}evaluations/${config}/requirement/`;
// workspace/evals/evals.constants.js EVALS_COPY: requiredLabel, thresholdLabel, passAt and editNamed.
const requiredLabel = (name: string) => `Required: ${name}`;
const thresholdLabel = (name: string) => `Pass threshold for ${name}`;
const passAt = (percent: number) => `pass ≥ ${percent}%`;
const editLabel = (name: string) => `Edit ${name}`;
// frontend/src/sections/common/EvalPicker/EvalPickerConfigFull.jsx: the version chip and the save button;
// workspace/evals/AddEvaluationDrawer.jsx: the message after a save.
const VERSION_CHIP = 'eval-picker-pin-status';
const PINNED_V1 = 'Pinned · V1';
const UPDATE = 'Update Evaluation';
const UPDATED = 'Evaluation updated';

const MODEL = 'gpt-4o';
const V1_THRESHOLD = 0.5;
const V2_THRESHOLD = 0.6;
const OWN_PERCENT = 80;
const CHOICE_SCORES = { Yes: 1, No: 0 };

interface Created { result: { id: string } }
interface VersionRow { id: string; version_number: number; is_default: boolean }
interface AddedEvalConfigs { created_eval_configs: { id: string }[] }
interface SelectedEval { id: string; name: string; required: boolean; pass_threshold: number }
interface EnvironmentDetail { overview: { name: string }; evaluations: { selected: SelectedEval[] } }
interface StoredConfig {
  required: string | null; pass_threshold: string | null; version_pin: string | null; pinned_version_id: string | null;
  scores: Record<string, number> | null; earlier_judge_scores: Record<string, number> | null;
}

test(
  'SIM-E2E-141: a person saves an evaluation\'s settings again and it stays required, keeps its own pass threshold and stays on its pinned version',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-141',
      area: 'simulate',
      userGoal:
        'A person opens the settings of an evaluation that is required, has its own pass threshold and is pinned to an earlier version, and saves them. It is still required, still passes at the same score, and opens again on the same version. Not claimed: changing a setting in the same save, choosing Default version, and the other pages that share this editor.',
      steps: [
        'seed a built environment (lib/simulate-seed.ts, seedHarnessEnvironment)',
        'through the API, create an agent evaluation with threshold 0.5 (V1), change its threshold to 0.6 (V2, the default), add it to the environment pinned to V1, and make it required with a threshold of its own, 0.8; its run_config also holds the choice scores an earlier decision model judge left',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar, a search for the seeded name, its row, then its Evaluations tab',
        'choose Edit on the evaluation, then Update Evaluation',
        'choose Edit on it again and read the version it opens on',
      ],
      backendChecks: [
        'before and after the save the environment detail lists exactly the minted evaluation under evaluations.selected, required, with pass_threshold 0.8',
        'after the save simulate_eval_config.config holds required true, pass_threshold 0.8, version_pin v1 and the id of V1',
        'the save moves the choice scores out of run_config, where they would win over later edits of the scores',
      ],
      browserChecks: [
        'after the save the evaluation\'s Required switch is still on and its threshold still reads "pass ≥ 80%"',
        'opened again, the editor reads "Pinned · V1"',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(9 * UI_READY);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const evalName = `e2e-keeps-${suffix}`;
    const templateName = `e2e-pinned-tpl-${suffix}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
    });
    const templateId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
      name: templateName,
      eval_type: 'agent',
      mode: 'quick',
      output_type: 'deterministic',
      pass_threshold: V1_THRESHOLD,
      choice_scores: CHOICE_SCORES,
      model: MODEL,
      instructions: 'Answer Yes when {{summary}} says the refund was issued.',
      check_internet: false,
      error_localizer_enabled: false,
    })).result.id;
    await actor.api.put(`${TEMPLATES}${templateId}/update/`, { pass_threshold: V2_THRESHOLD });
    const versions = await probe.pg<VersionRow>(
      `SELECT id::text AS id, version_number, is_default
         FROM model_hub_eval_template_version
        WHERE eval_template_id = $1 AND deleted = false
        ORDER BY version_number`, [templateId]);
    expect(versions.map(one => [one.version_number, one.is_default])).toEqual([[1, false], [2, true]]);
    const pinnedId = versions[0].id;
    const configId = (await actor.api.post<AddedEvalConfigs>(addEvals(seed.runTestId!), {
      evaluations_config: [{
        template_id: templateId,
        name: evalName,
        model: MODEL,
        mapping: { summary: 'call.call_summary' },
        config: {
          version_pin: 'v1',
          run_config: {
            model: MODEL, agent_mode: 'quick', check_internet: false, version_pin: 'v1', pinned_version_id: pinnedId,
            // A decision model judge keeps its scores here (serializeEvalConfig.js getDecisionRunConfigOverrides); the
            // editor sends them back beside run_config for any other judge.
            choice_scores: CHOICE_SCORES,
          },
        },
      }],
    })).created_eval_configs[0].id;
    await actor.api.patch(requirement(seed.environmentId, configId), {
      required: true, pass_threshold: OWN_PERCENT / 100,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      evalName, templateName, organizationId: actor.organizationId, environmentId: seed.environmentId,
      runTestId: seed.runTestId, templateId, versions, evalConfigId: configId,
    }) });

    const kept = [expect.objectContaining({
      id: configId, name: evalName, required: true, pass_threshold: OWN_PERCENT / 100,
    })];
    const before = await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId));
    const envName = before.overview.name;
    await testInfo.attach('environment-name', { contentType: 'text/plain', body: envName });
    expect(envName).toMatch(/^e2e-harness-/);
    expect(before.evaluations.selected).toEqual(kept);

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

    const required = page.getByRole('checkbox', { name: requiredLabel(evalName), exact: true });
    const threshold = page.getByRole('button', { name: thresholdLabel(evalName), exact: true });
    const edit = page.getByRole('button', { name: editLabel(evalName), exact: true });
    const versionChip = page.getByTestId(VERSION_CHIP);
    await test.step('open its Evaluations tab', async () => {
      await page.getByRole('tab', { name: EVALUATIONS_TAB }).click({ timeout: UI_READY });
      await expect(required).toBeChecked({ timeout: UI_READY });
      await expect(threshold).toHaveText(passAt(OWN_PERCENT), { timeout: UI_READY });
    }, { timeout: UI_READY });
    await test.step('open the evaluation\'s settings and save them', async () => {
      await edit.click({ timeout: UI_READY });
      await expect(versionChip).toBeVisible({ timeout: UI_READY });
      await page.getByRole('button', { name: UPDATE, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByText(UPDATED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(versionChip).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const after = await actor.api.get<EnvironmentDetail>(environmentDetail(seed.environmentId));
    expect(after.evaluations.selected).toEqual(kept);
    const stored = await probe.pg<StoredConfig>(
      `SELECT config ->> 'required' AS required, config ->> 'pass_threshold' AS pass_threshold,
              config ->> 'version_pin' AS version_pin, config -> 'run_config' ->> 'pinned_version_id' AS pinned_version_id,
              config -> 'choice_scores' AS scores, config -> 'run_config' -> 'choice_scores' AS earlier_judge_scores
         FROM simulate_eval_config WHERE id = $1 AND deleted = false`, [configId]);
    expect(stored).toEqual([{
      required: 'true', pass_threshold: String(OWN_PERCENT / 100), version_pin: 'v1', pinned_version_id: pinnedId,
      scores: CHOICE_SCORES, earlier_judge_scores: null,
    }]);

    await test.step('open the settings again on the pinned version', async () => {
      await expect(required).toBeChecked({ timeout: UI_READY });
      await expect(threshold).toHaveText(passAt(OWN_PERCENT), { timeout: UI_READY });
      await edit.click({ timeout: UI_READY });
      await expect(versionChip).toHaveText(PINNED_V1, { timeout: UI_READY });
    }, { timeout: UI_READY });
  },
);
