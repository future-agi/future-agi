import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedStoppedFirstBuild } from '../simulate/first-build-newer-version.seed';
import { followProductionOn } from './hand-picked-version-stops-following.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's "Environments" link.
const NAV_ENVIRONMENTS = 'Environments';
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx: the list's search box.
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/overview/overview.constants.js AGENT_SUMMARY_COPY: the end of
// the agent's line (overview/agentLine.js), its menu with the versions drawer (workspace/agents/AgentVersionsPanel.jsx,
// one row per version) and the link to the agent's page.
const FOLLOWS_PRODUCTION = / · default: production$/;
const DEFAULT_V1 = / · default v1$/;
const VIEW_AGENT = 'View agent';
const MORE_AGENT_ACTIONS = 'More agent actions';
const MANAGE_VERSIONS = 'Manage versions';
const versionRow = (id: string) => `agent-version-${id}`;
// frontend/src/sections/simulate/environments/workspace/versions/versions.constants.ts makeDefault.
const MAKE_V1_DEFAULT = 'Make v1 the default';
const CONFIRM_TITLE = 'Make v1 the default agent version?';
const CONFIRM = 'Make default';
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx: a row's cells. The policy texts
// are policyLabel in environmentPolicy.js.
const testing = (id: string) => `testing-${id}`;
const policy = (id: string) => `policy-${id}`;
// frontend/src/api/simulate-environments/versions.js moveDefaultPath.
const moveDefaultPath = (environmentId: string, versionId: string) =>
  `/simulate/api/harness-environments/${environmentId}/versions/agent/${versionId}/default/`;
const ENVIRONMENTS = '/simulate/api/harness-environments/';
// futureagi/simulate/services/harness_agent_versions.py POLICY_KEY and HAND_MOVE_KEY.
const POLICY_KEY = 'agent_policy';
const HAND_MOVE_KEY = 'agent_default_hand_move';

type StoredState = { default_version_id: string; policy: string; hand_moved_to: string | null };
type EnvironmentsPage = { results: { id: string; agent_policy: string; agent_version: { id: string } | null }[] };

test(
  'AGENT-E2E-043: picking an older agent version by hand pins the environment to it instead of following production',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-043',
      area: 'agents',
      userGoal: 'A developer whose environment follows production on v2 makes v1 its default by hand, and the agent\'s page then says the environment is on v1 by default with v2 in production, not that it still follows production. Shown on an environment whose first build stopped, where the default moves at once. Not claimed: a finished environment, whose move waits for a check no sandbox on this stack can run (backend tests cover it).',
      steps: [
        'seed an environment that follows production on v2 of its agent, with v1 the older version (lib/environment-seed.ts, flows/simulate/first-build-newer-version.seed.ts, hand-picked-version-stops-following.seed.ts)',
        'sign in through the sign-in page, open Environments from the sidebar, search for the environment and open it',
        'open More agent actions, then Manage versions, press Make default on v1 and confirm',
        'close the drawer, press View agent and open the agent\'s Environments tab',
      ],
      backendChecks: [
        'before: the environment is on v2 with policy follow and no move by hand',
        'the page\'s POST .../versions/agent/{v1}/default/ answers 200',
        'after: Postgres holds v1, policy pinned and a move by hand to v1, and the environments list says the same',
      ],
      browserChecks: [
        'the environment\'s agent line ends default: production before, and default v1 after',
        'the agent\'s row for the environment reads Default v1 · v2 in production and tests v1',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Three docker exec seeds and the reads (60 s), then sign-in 2, the environment 3, the move 3 and the agent 3, each
    // x UI_READY.
    test.setTimeout(11 * UI_READY + 60_000);
    const token = `e2e-agent43-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const environmentName = `${token}-env`;
    const agentName = `${token}-agent`;
    const { environmentId } = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name: environmentName,
      agentName,
      agentVersion: true,
    });
    const versions = seedStoppedFirstBuild({ organizationId: actor.organizationId, environmentId });
    const { agentDefinitionId } = followProductionOn({
      organizationId: actor.organizationId,
      environmentId,
      productionVersionId: versions.v2,
    });
    const production = `v${versions.v2Number}`;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentName, agentName, environmentId,
      agentDefinitionId, ...versions,
    }, null, 2) });

    const readStored = async (name: string) => {
      const rows = await probe.pg<StoredState>(
        `SELECT agent_version_id::text AS default_version_id, payload -> 'metadata' ->> $2 AS policy,
                payload -> 'metadata' -> $3 ->> 'to' AS hand_moved_to
           FROM simulate_hosted_harness_job WHERE id = $1`,
        [environmentId, POLICY_KEY, HAND_MOVE_KEY],
      );
      await testInfo.attach(name, { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
      return rows;
    };

    await test.step('storage: the environment follows production on v2', async () => {
      expect(await readStored('stored-before')).toEqual([
        { default_version_id: versions.v2, policy: 'follow', hand_moved_to: null },
      ]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const workspacePanel = page.getByTestId('workspace-panel-scroll');

    await test.step('open the environment: it follows production', async () => {
      await page.getByRole('navigation').getByRole('link', { name: NAV_ENVIRONMENTS, exact: true })
        .click({ timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(environmentName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: environmentName }).getByText(environmentName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${environmentId}\\b`), { timeout: UI_READY });
      await expect(workspacePanel.getByText(FOLLOWS_PRODUCTION)).toBeVisible({ timeout: UI_READY });
    }, { timeout: 3 * UI_READY });

    await test.step('make v1 its default by hand', async () => {
      await page.getByRole('button', { name: MORE_AGENT_ACTIONS, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: MANAGE_VERSIONS, exact: true }).click({ timeout: UI_READY });
      const v1 = page.getByTestId(versionRow(versions.v1));
      await v1.getByRole('button', { name: MAKE_V1_DEFAULT, exact: true }).click({ timeout: UI_READY });
      const moved = page.waitForResponse((response) => response.request().method() === 'POST'
        && new URL(response.url()).pathname === moveDefaultPath(environmentId, versions.v1), { timeout: UI_READY });
      const dialog = page.getByRole('dialog').filter({ hasText: CONFIRM_TITLE });
      await dialog.getByRole('button', { name: CONFIRM, exact: true }).click({ timeout: UI_READY });
      const response = await moved;
      expect(response.request().postDataJSON()).toEqual({ expected_default_id: versions.v2 });
      expect(response.status(), await response.text()).toBe(200);
      await expect(dialog).toHaveCount(0, { timeout: UI_READY });
      await expect(v1.getByRole('button', { name: MAKE_V1_DEFAULT, exact: true })).toHaveCount(0, { timeout: UI_READY });
      await page.keyboard.press('Escape');
      await expect(v1).toHaveCount(0, { timeout: UI_READY });
      await expect(workspacePanel.getByText(DEFAULT_V1)).toBeVisible({ timeout: UI_READY });
      await expect(workspacePanel.getByText(FOLLOWS_PRODUCTION)).toHaveCount(0);
      await testInfo.attach('environment', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 3 * UI_READY });

    await test.step('the agent says the environment is on v1, with v2 in production', async () => {
      await page.getByRole('link', { name: VIEW_AGENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${agentDefinitionId}/overview`),
        { timeout: UI_READY },
      );
      await page.getByRole('tab', { name: 'Environments 1', exact: true }).click({ timeout: UI_READY });
      await expect(page.getByTestId(policy(environmentId)))
        .toHaveText(`Default v1 · ${production} in production`, { timeout: UI_READY });
      await expect(page.getByTestId(testing(environmentId))).toHaveText('v1');
      await testInfo.attach('agent-environments', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 3 * UI_READY });

    await test.step('storage and api: the environment is pinned to v1 by hand', async () => {
      expect(await readStored('stored-after')).toEqual([
        { default_version_id: versions.v1, policy: 'pinned', hand_moved_to: versions.v1 },
      ]);
      const list = await actor.api.get<EnvironmentsPage>(ENVIRONMENTS, {
        agent_definition_id: agentDefinitionId, page: 1, limit: 100,
      });
      expect(list.results.map(({ id, agent_policy, agent_version }) => ({ id, agent_policy, version: agent_version?.id })))
        .toEqual([{ id: environmentId, agent_policy: 'pinned', version: versions.v1 }]);
    });
  },
);
