import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedStoppedFirstBuild } from './first-build-newer-version.seed';
import { finishBuildOnVersion, giveAgentToEnvironment } from './build-finishes-on-newer-version.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's "Agents" link.
const NAV_AGENTS = 'Agents';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const AGENT_SEARCH = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentDetailHeader.jsx: who changes this agent's versions.
const MANAGED_BY = 'agent-managed-by';
// frontend/src/sections/agent-playground/connected/detail/AgentVersionsTab.jsx: test ids and the active version's pill.
const VERSION_ENTRY = 'version-entry';
const VERSION_LABEL = 'version-label';
const IN_PRODUCTION = 'In production';
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx: each row's Testing cell.
const testing = (id: string) => `testing-${id}`;
// frontend/src/utils/axios.js agentDefinitions.detail.
const agentPath = (id: string) => `/simulate/agent-definitions/${id}/`;

type VersionRow = { id: string; status: string; activated: boolean };
type AgentDetail = { managed_by_environment: boolean; active_version: { id: string; version_number: number } | null };

test(
  'SIM-E2E-149: a first build that finishes on a newer agent version makes that version the agent\'s active one',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-149',
      area: 'simulate',
      userGoal: 'A developer whose first build stopped on v1 of the agent the environment made, and then finished on v2, sees v2 as the version in production on the agent\'s page and v2 under test in the environment, not v1. Not claimed: the resume itself, which needs a sandbox (backend tests cover it).',
      steps: [
        'seed a stopped first build on v1 of an agent the environment owns, with a checked v2 (lib/environment-seed.ts, first-build-newer-version.seed.ts, build-finishes-on-newer-version.seed.ts)',
        'sign in through the sign-in page, open Agents from the sidebar, search for the agent and open it',
        'on its Versions tab, read v1 as the version in production',
        'resume and finish the build on v2 with the seed\'s second script, then reload the page',
        'read the Versions tab again, then the Environments tab',
      ],
      backendChecks: [
        'before: v1 is active and v2 a draft in Postgres',
        'after: v2 is active with an activation time, v1 is archived, and the finished environment is on v2',
        'GET /simulate/agent-definitions/{id}/ names v2 as active_version, on an agent an environment manages',
      ],
      browserChecks: [
        'In production moves from v1\'s entry to v2\'s, on an agent that reads Managed by the environment',
        'the environment\'s row tests v2',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Four docker exec seeds and the reads (90 s), then sign-in 2, the agent 4, the reload 2 and the Environments tab 2,
    // each x UI_READY.
    test.setTimeout(10 * UI_READY + 90_000);
    const token = `e2e-sim149-${testInfo.workerIndex}-${Date.now().toString(36)}`;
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
    const { agentDefinitionId } = giveAgentToEnvironment({ organizationId: actor.organizationId, environmentId });
    const next = `v${versions.v2Number}`;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentName, agentName, environmentId,
      agentDefinitionId, ...versions,
    }, null, 2) });

    const readVersions = async (name: string) => {
      const rows = await probe.pg<VersionRow>(
        `SELECT id::text, status, activated_at IS NOT NULL AS activated
           FROM simulate_agent_version WHERE agent_definition_id = $1 ORDER BY version_number`,
        [agentDefinitionId],
      );
      await testInfo.attach(name, { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
      return rows;
    };
    const productionPill = (label: string) => page.getByTestId(VERSION_ENTRY)
      .filter({ has: page.getByTestId(VERSION_LABEL).filter({ hasText: new RegExp(`^${label}$`) }) })
      .getByText(IN_PRODUCTION, { exact: true });

    await test.step('storage: v1 is active and v2 a draft', async () => {
      expect(await readVersions('versions-before')).toEqual([
        { id: versions.v1, status: 'active', activated: true },
        { id: versions.v2, status: 'draft', activated: false },
      ]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the agent: v1 is in production', async () => {
      await page.getByRole('navigation').getByRole('link', { name: NAV_AGENTS, exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(AGENT_SEARCH).fill(agentName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: agentName }).getByText(agentName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${agentDefinitionId}/overview`),
        { timeout: UI_READY },
      );
      await expect(page.getByTestId(MANAGED_BY)).toHaveText(`Managed by ${environmentName}`, { timeout: UI_READY });
      await page.getByRole('tab', { name: 'Versions 2', exact: true }).click({ timeout: UI_READY });
      await expect(productionPill('v1')).toBeVisible({ timeout: UI_READY });
      await expect(productionPill(next)).toHaveCount(0);
    }, { timeout: 4 * UI_READY });

    await test.step('the build resumes and finishes on v2', async () => {
      finishBuildOnVersion({
        organizationId: actor.organizationId, environmentId, nextVersionId: versions.v2,
      });
    });

    await test.step('the agent now has v2 in production', async () => {
      await page.reload({ timeout: UI_READY });
      await expect(productionPill(next)).toBeVisible({ timeout: UI_READY });
      await expect(productionPill('v1')).toHaveCount(0);
      await testInfo.attach('agent-versions', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 2 * UI_READY });

    await test.step('its environment tests v2', async () => {
      await page.getByRole('tab', { name: 'Environments 1', exact: true }).click({ timeout: UI_READY });
      await expect(page.getByTestId(testing(environmentId))).toHaveText(next, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('storage and api: v2 is active, v1 archived, and the environment finished on v2', async () => {
      expect(await readVersions('versions-after')).toEqual([
        { id: versions.v1, status: 'archived', activated: true },
        { id: versions.v2, status: 'active', activated: true },
      ]);
      const jobs = await probe.pg<{ state: string; agent_version_id: string; built: boolean }>(
        `SELECT state, agent_version_id::text, environment_version_id IS NOT NULL AS built
           FROM simulate_hosted_harness_job WHERE id = $1`,
        [environmentId],
      );
      expect(jobs).toEqual([{ state: 'completed', agent_version_id: versions.v2, built: true }]);
      const agent = await actor.api.get<AgentDetail>(agentPath(agentDefinitionId));
      expect(agent).toMatchObject({
        managed_by_environment: true,
        active_version: { id: versions.v2, version_number: versions.v2Number },
      });
    });
  },
);
