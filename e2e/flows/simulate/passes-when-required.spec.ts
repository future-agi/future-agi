import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link) and
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/WorkspaceTabLabel.jsx: the label, then the scenario count.
const SCENARIOS_TAB = /^Scenarios\b/;
// frontend/src/sections/simulate/environments/workspace/scenarios/: ScenarioTableRow.tsx (the row's name),
// ScenarioDrawer.jsx (Edit scenario), ScenarioEditor.jsx (Passes when), scenarioEditor.constants.js EDITOR_COPY.
const openRow = (scenario: string) => `Open ${scenario}`;
const EDIT_SCENARIO = 'Edit scenario';
const PASSES_WHEN = 'Passes when';
const PASSES_WHEN_HINT = 'What a pass looks like. Evals grade against this.';
const PASSES_WHEN_REQUIRED = 'Required. Describe what a pass looks like.';
const SAVE_SCENARIO = 'Save scenario';
// frontend/src/api/simulate-environments/scenarios.js scenariosAmendPath and futureagi/simulate/urls.py.
const amendPath = (environmentId: string) => `/simulate/api/harness-jobs/${environmentId}/scenarios/amend/`;
// futureagi/simulate/views/harness_environment.py, the environment's detail.
const environmentPath = (id: string) => `/simulate/api/harness-environments/${id}/`;
// futureagi/simulate/models/harness_versioning.py HarnessSuiteVersion.Meta.db_table.
const SUITE_VERSION_TABLE = 'simulate_harness_suite_version';
// frontend/src/api/simulate-environments/reviewedScenarioText.js: the block an older saved suite keeps after the
// criterion, which the editor hides.
const HIDDEN_BLOCK = `\n\nReviewed source expectations: ${JSON.stringify({ citations: [], starting_facts: [] })}`;
// futureagi/simulate/services/harness_provider.py _scenario_value_problem.
const TESTS_REFUSED = 'tests must say what the scenario checks';

interface Receipt { scenario: string; outcome: string; why: string; code: string; field: string | null }
interface AmendAnswer { receipts: Receipt[] }

const postTo = (path: string) => (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-145: a person cannot save a scenario with an empty Passes when, even with a hidden block stored behind it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-145',
      area: 'simulate',
      userGoal:
        'A person editing a scenario whose Passes when still carries an older, hidden source block clears the field, is told it is required and cannot save, then writes a new criterion and saves it',
      steps: [
        'seed a built environment with one editable scenario, then store a minted criterion followed by the hidden reviewed-source block through the amend API',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar and a search for its name',
        'open Scenarios, the scenario, then Edit scenario',
        'replace Passes when with spaces only',
        'write a new criterion and press Save scenario',
        'send an amend whose Passes when is only the hidden block, as a client that skips the editor could',
      ],
      backendChecks: [
        'the page\'s POST /simulate/api/harness-jobs/{id}/scenarios/amend/ answers 200 with the change applied',
        'the draft in simulate_harness_suite_version holds exactly the new criterion followed by the hidden block',
        'the amend holding only the hidden block is refused with edit_invalid on tests, and the draft does not change',
      ],
      browserChecks: [
        'Passes when shows only the criterion, not the hidden block',
        'with spaces only, the field is invalid and says it is required, and Save scenario is disabled',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(10 * UI_READY);
    const token = `${testInfo.workerIndex}${Date.now().toString(36)}`;
    const first = `The agent confirms the refund amount ${token}`;
    const next = `The agent reads the refund number back ${token}`;
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
      editableScenarios: true,
    });
    const [scenario] = seed.scenarioKeys;
    const { overview: { name } } = await actor.api.get<{ overview: { name: string } }>(
      environmentPath(seed.environmentId));
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, scenario, first, next, organizationId: actor.organizationId, environmentId: seed.environmentId,
    }) });

    const amendTests = async (value: string) => {
      const answer = await actor.api.request<AmendAnswer>('post', amendPath(seed.environmentId), {
        data: { rework: false, changes: [{ op: 'set_field', scenario, field: 'tests', value }] },
      });
      expect(answer.status).toBe(200);
      return answer.body.receipts.map(({ outcome, code, field, why }) => ({ outcome, code, field, why }));
    };
    const draftTests = async () => {
      const rows = await probe.pg<{ documents: { scenarios: { name?: string; tests?: string }[] } }>(
        `SELECT documents FROM ${SUITE_VERSION_TABLE} WHERE job_id = $1 AND status = 'draft' AND deleted = false`,
        [seed.environmentId]);
      expect(rows).toHaveLength(1);
      return rows[0].documents.scenarios.filter((one) => one.name === scenario).map((one) => one.tests);
    };

    await test.step('api: store the criterion with the hidden block behind it', async () => {
      expect(await amendTests(first + HIDDEN_BLOCK)).toEqual([
        { outcome: 'applied', code: 'applied', field: 'tests', why: 'tests updated' },
      ]);
      expect(await draftTests()).toEqual([first + HIDDEN_BLOCK]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the environment', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(name, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: name }).getByText(name, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${seed.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    const passesWhen = page.getByLabel(PASSES_WHEN, { exact: true });
    const save = page.getByRole('button', { name: SAVE_SCENARIO, exact: true });

    await test.step('open the scenario in the editor', async () => {
      await page.getByRole('tab', { name: SCENARIOS_TAB }).click({ timeout: UI_READY });
      await page.getByRole('row', { name: openRow(scenario), exact: true }).click({ timeout: UI_READY });
      await page.getByRole('button', { name: EDIT_SCENARIO, exact: true }).click({ timeout: UI_READY });
      await expect(passesWhen).toHaveValue(first, { timeout: UI_READY });
      await expect(page.getByText(PASSES_WHEN_HINT, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('clear Passes when: it is required and Save is off', async () => {
      await passesWhen.fill('   ', { timeout: UI_READY });
      await expect(page.getByText(PASSES_WHEN_REQUIRED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(passesWhen).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
      await expect(save).toBeDisabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('write a new criterion and save it', async () => {
      await passesWhen.fill(next, { timeout: UI_READY });
      await expect(page.getByText(PASSES_WHEN_HINT, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(save).toBeEnabled({ timeout: UI_READY });
      const saved = page.waitForResponse(postTo(amendPath(seed.environmentId)), { timeout: UI_READY });
      await save.click({ timeout: UI_READY });
      const response = await saved;
      const raw = await response.text();
      await testInfo.attach('save', { contentType: 'application/json', body: JSON.stringify({
        status: response.status(), sent: response.request().postData(), body: raw,
      }) });
      expect(response.status()).toBe(200);
      expect((JSON.parse(raw) as AmendAnswer).receipts).toEqual([
        expect.objectContaining({ scenario, outcome: 'applied', code: 'applied', field: 'tests' }),
      ]);
      expect(await draftTests()).toEqual([next + HIDDEN_BLOCK]);
    }, { timeout: UI_READY });

    await test.step('api: an amend holding only the hidden block is refused', async () => {
      expect(await amendTests(HIDDEN_BLOCK)).toEqual([
        { outcome: 'refused', code: 'edit_invalid', field: 'tests', why: TESTS_REFUSED },
      ]);
      expect(await draftTests()).toEqual([next + HIDDEN_BLOCK]);
    });
  },
);
