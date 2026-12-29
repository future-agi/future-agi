import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedDeclaredTable } from './world-table-columns.seed';

const UI_READY = 60_000;

// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link) and
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/workspaceTabs.constants.ts WORKSPACE_TAB_GROUPS and
// WORKSPACE_SUB_TAB_LABEL.
const WORLD_TAB = 'World';
const WORLD_VIEWS = 'World views';
const TOOLS_AND_DATA = 'Tools & data';
// frontend/src/sections/simulate/environments/workspace/world/world.constants.js WORLD_CARD_COPY.noToolUsesIt.
const NO_TOOL_USES_IT = 'No tool uses it';
// futureagi/simulate/views/harness_environment.py, the environment's detail.
const environmentPath = (id: string) => `/simulate/api/harness-environments/${id}/`;
// futureagi/simulate/models/harness_versioning.py HarnessEnvironmentVersion.Meta.db_table.
const ENVIRONMENT_VERSION_TABLE = 'simulate_harness_environment_version';

const ROWS = 12;
const COLUMNS = [
  { name: 'state', type: 'JSONB' },
  { name: 'agent_id', type: 'TEXT' },
  { name: 'session_id', type: 'TEXT' },
];
const PRIMARY_KEY = ['session_id', 'agent_id'];

interface WorldDetail {
  world: { tables: { name: string; rows: number; note: string | null; fields: { name: string; type: string }[] }[] };
}

test(
  'SIM-E2E-143: a person reads the real columns of a table the build declared with fields and a primary key',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-143',
      area: 'simulate',
      userGoal:
        'A person whose build described a table as fields plus a primary key opens the World tab and sees the table\'s three real columns with their types, not two columns named after the wrapper',
      steps: [
        'seed a built environment, then record a rebuild whose contract declares one minted table as {fields, primary_key} and a seeded store holding 12 rows of it (world-table-columns.seed.ts)',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar and a search for its name',
        'open the World tab, which opens on Tools & data',
        'read the table\'s row, then open it and read its columns',
      ],
      backendChecks: [
        'GET /simulate/api/harness-environments/{id}/ lists exactly the minted table under world.tables, with 12 rows and its three columns and types',
        'simulate_harness_environment_version.documents still holds the contract\'s {fields, primary_key} declaration for the table, so the page read that shape',
      ],
      browserChecks: [
        'the table\'s row shows its name, its store, 12 rows, 3 columns and that no tool uses it',
        'the opened row lists exactly state JSONB, agent_id TEXT and session_id TEXT',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(9 * UI_READY);
    const token = `${testInfo.workerIndex}${Date.now().toString(36)}`;
    const name = `e2e-world-columns-${token}`;
    const table = `agent_sessions_${token}`;
    const declaration = {
      fields: Object.fromEntries(COLUMNS.map((column) => [column.name, column.type])),
      primary_key: PRIMARY_KEY,
    };
    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name,
      agentName: `support-${token}`,
    });
    const declared = seedDeclaredTable({
      organizationId: actor.organizationId,
      environmentId: environment.environmentId,
      table,
      rows: ROWS,
      declaration,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, table, organizationId: actor.organizationId, environmentId: environment.environmentId, ...declared,
    }) });

    await test.step('api: the detail lists the table with its real columns', async () => {
      const detail = await actor.api.get<WorldDetail>(environmentPath(environment.environmentId));
      await testInfo.attach('world-tables', {
        contentType: 'application/json', body: JSON.stringify(detail.world.tables),
      });
      expect(detail.world.tables).toEqual([
        { name: table, rows: ROWS, note: 'sessions · postgres', fields: COLUMNS },
      ]);
    });

    await test.step('storage: the version still holds the wrapped declaration', async () => {
      const rows = await probe.pg<{ data_schema: Record<string, unknown> }>(
        `SELECT documents -> 'contract' -> 'data_schema' AS data_schema
           FROM ${ENVIRONMENT_VERSION_TABLE} WHERE id = $1 AND job_id = $2`,
        [declared.environmentVersionId, environment.environmentId]);
      expect(rows).toEqual([{ data_schema: { [table]: declaration } }]);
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

    await test.step('open the World tab on Tools & data', async () => {
      await page.getByRole('tab', { name: WORLD_TAB, exact: true }).click({ timeout: UI_READY });
      await expect(page.getByRole('tablist', { name: WORLD_VIEWS })
        .getByRole('tab', { name: TOOLS_AND_DATA, exact: true }))
        .toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('read the table and its columns', async () => {
      const row = page.getByRole('button').filter({ has: page.getByText(table, { exact: true }) });
      await expect(row).toHaveAttribute('aria-expanded', 'false', { timeout: UI_READY });
      await expect(row.locator('p')).toHaveText(
        [table, 'sessions · postgres', String(ROWS), String(COLUMNS.length), NO_TOOL_USES_IT],
        { timeout: UI_READY });
      await row.getByText(table, { exact: true }).click({ timeout: UI_READY });
      await expect(row).toHaveAttribute('aria-expanded', 'true', { timeout: UI_READY });
      await expect(row.locator('xpath=following-sibling::div[1]').locator('p')).toHaveText(
        COLUMNS.flatMap((column) => [column.name, column.type]), { timeout: UI_READY });
    }, { timeout: UI_READY });
  },
);
