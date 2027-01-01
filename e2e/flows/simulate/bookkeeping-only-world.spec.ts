import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedBuiltStore } from './bookkeeping-only-world.seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link) and
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/workspaceTabs.constants.ts WORKSPACE_TAB_GROUPS and
// WORKSPACE_SUB_TAB_LABEL.
const OVERVIEW_TAB = 'Overview';
const WORLD_TAB = 'World';
const WORLD_VIEWS = 'World views';
const TOOLS_AND_DATA = 'Tools & data';
// frontend/src/sections/simulate/environments/workspace/overview/sourceToSandbox.constants.js MAP_COPY.title,
// groups.rules.label and rulesRight.
const MAP_TITLE = 'How the world was built';
const RULES_GROUP = ['Rules', '1 mapped'];
// frontend/src/sections/simulate/environments/workspace/world/world.constants.js WORLD_COPY.noWorld.
const NO_WORLD_TITLE = 'No world to reset';
const NO_WORLD_SUBTITLE =
  'This agent calls its own systems, so there is no seeded data to restore between scenarios.';
// futureagi/simulate/views/harness_environment.py, the environment's detail.
const environmentPath = (id: string) => `/simulate/api/harness-environments/${id}/`;

// futureagi/simulate/services/harness_environment_evidence.py is_internal_table: ALK's own tables and the seed marker.
const BOOKKEEPING = { _alk_action_keys: 2, _alk_actors: 5, harness_seed_sentinel: 1 };

interface WorldDetail {
  world: { tables: { name: string }[]; stores: { tables: { name: string; rows: number; internal?: boolean }[] }[] };
}

test(
  'SIM-E2E-144: a person whose environment holds only bookkeeping tables is told there is no world to reset',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-144',
      area: 'simulate',
      userGoal:
        'A person whose agent has no seeded data opens the environment and is told there is no world to reset, instead of seeing the test runner\'s own tables counted as stores',
      steps: [
        'seed a built environment whose contract has one rule and no tools or tables, then give it a built store that holds only bookkeeping tables (bookkeeping-only-world.seed.ts)',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar and a search for its name',
        'read How the world was built on Overview, which opens first',
        'open the World tab, which opens on Tools & data',
      ],
      backendChecks: [
        'GET /simulate/api/harness-environments/{id}/ marks all three seeded tables internal under world.stores and lists no world.tables',
      ],
      browserChecks: [
        'Overview maps the one rule and counts no stores',
        'the World tab says there is no world to reset',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(8 * UI_READY);
    const token = `${testInfo.workerIndex}${Date.now().toString(36)}`;
    const name = `e2e-bookkeeping-world-${token}`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name,
      agentName: `support-${token}`,
      environmentVersions: 2,
    });
    const store = seedBuiltStore({
      organizationId: actor.organizationId,
      environmentId: environment.environmentId,
      rowCounts: BOOKKEEPING,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, organizationId: actor.organizationId, environmentId: environment.environmentId, ...store,
    }) });

    await test.step('api: every seeded table is marked internal', async () => {
      const { world } = await actor.api.get<WorldDetail>(environmentPath(environment.environmentId));
      await testInfo.attach('world', { contentType: 'application/json', body: JSON.stringify(world) });
      expect(world.tables).toEqual([]);
      expect(world.stores.map((one) => one.tables.map(({ name: table, rows, internal }) => ({ table, rows, internal }))))
        .toEqual([Object.entries(BOOKKEEPING).map(([table, rows]) => ({ table, rows, internal: true }))]);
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
      await expect(page).toHaveURL(new RegExp(`/environments/${environment.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    await test.step('read how the world was built on Overview', async () => {
      await expect(page.getByRole('tab', { name: OVERVIEW_TAB, exact: true }))
        .toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(page.getByText(MAP_TITLE, { exact: true })
        .locator('xpath=../following-sibling::div[1]').locator('p'))
        .toHaveText(RULES_GROUP, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open the World tab and read that there is no world', async () => {
      await page.getByRole('tab', { name: WORLD_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByRole('tablist', { name: WORLD_VIEWS })
        .getByRole('tab', { name: TOOLS_AND_DATA, exact: true }))
        .toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(page.getByText(NO_WORLD_TITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(NO_WORLD_SUBTITLE, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });
  },
);
