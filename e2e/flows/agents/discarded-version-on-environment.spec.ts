import type { Page, Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedStoppedFirstBuild } from '../simulate/first-build-newer-version.seed';
import { finishBuildWithFailedNewerVersion } from './discarded-version-on-environment.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/hooks/useEnvironmentStatusSocket.ts ENVIRONMENT_LIST_STALE_TIME_MS: how long the environment page reuses
// a versions answer it already has.
const VERSIONS_FRESH_MS = 30_000;
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's "Environments" link.
const NAV_ENVIRONMENTS = 'Environments';
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx: the list's search box.
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/simulate/environments/workspace/overview/overview.constants.js AGENT_SUMMARY_COPY: the agent's
// menu, its versions drawer (workspace/agents/AgentVersionsPanel.jsx) and the link to the agent's page.
const MORE_AGENT_ACTIONS = 'More agent actions';
const MANAGE_VERSIONS = 'Manage versions';
const VIEW_AGENT = 'View agent';
// frontend/src/sections/simulate/environments/workspace/agents/AgentVersionsPanel.jsx: a version's row. Its badges are
// agents.constants.ts preflight.failed and versions/versions.constants.ts status.discarded.
const versionRow = (id: string) => `agent-version-${id}`;
const CHECK_FAILED = 'Check failed';
const DISCARDED = 'discarded';
// frontend/src/sections/agent-playground/connected/detail/AgentVersionsTab.jsx: test ids, row button and dialog.
const VERSION_ENTRY = 'version-entry';
const VERSION_LABEL = 'version-label';
const DISCARD = 'Discard';
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx: the row's button.
const OPEN = 'Open';
// frontend/src/api/simulate-environments/versions.js versionsPath, and frontend/src/utils/axios.js discardVersion.
const versionsPath = (environmentId: string) => `/simulate/api/harness-environments/${environmentId}/versions/`;
const discardPath = (agentId: string, versionId: string) =>
  `/simulate/agent-definitions/${agentId}/versions/${versionId}/discard/`;

type AgentVersionItem = { id: string; status: string; is_default: boolean; preflight_status: string | null };
type Versions = { agent: AgentVersionItem[] };
type StoredVersion = { preflight_status: string; default_version_id: string; state: string };

const readsVersions = (page: Page, environmentId: string): Promise<Response> => page.waitForResponse(
  (response) => response.request().method() === 'GET'
    && new URL(response.url()).pathname === versionsPath(environmentId),
  { timeout: 2 * UI_READY },
);

const versionOf = (versions: Versions, id: string) => {
  const found = versions.agent.find((one) => one.id === id);
  return found && { status: found.status, is_default: found.is_default, preflight_status: found.preflight_status };
};

test(
  'AGENT-E2E-039: an agent version discarded on the agent page reads discarded on the environment that lists it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-039',
      area: 'agents',
      userGoal: 'A developer who has just seen a failed agent version on an environment discards it on the agent\'s page, goes back to the environment and finds it discarded there, not still marked as failed. Not claimed: the same for a new version, a production change or a policy change (unit tests cover them).',
      steps: [
        'seed a finished environment on v1 whose agent has a newer v2 that failed its check (lib/environment-seed.ts, flows/simulate/first-build-newer-version.seed.ts, discarded-version-on-environment.seed.ts)',
        'sign in through the sign-in page, open Environments from the sidebar, search for the environment and open it',
        'open More agent actions, then Manage versions, and read Check failed on v2',
        'close the drawer and press View agent',
        'on the agent\'s Versions tab, discard v2 and confirm',
        'on its Environments tab, open the environment again and its Manage versions',
      ],
      backendChecks: [
        'the first versions answer says v2 is a failed draft; the one read on coming back says it is discarded',
        'the page\'s POST .../versions/{v2}/discard/ answers 200',
        'Postgres: v2\'s side row is discarded, and the environment is finished and still on v1',
      ],
      browserChecks: [
        'v2\'s row in the environment\'s drawer reads Check failed before, and discarded without Check failed after',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Three docker exec seeds and the reads (60 s), then sign-in 2, the environment 2, the drawer 2, the agent and the
    // discard 4, and the way back 3, each x UI_READY.
    test.setTimeout(13 * UI_READY + 60_000);
    const token = `e2e-agent39-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const environmentName = `${token}-env`;
    const agentName = `${token}-agent`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name: environmentName,
      agentName,
      agentVersion: true,
    });
    const versions = seedStoppedFirstBuild({
      organizationId: actor.organizationId,
      environmentId: environment.environmentId,
    });
    const { agentDefinitionId } = finishBuildWithFailedNewerVersion({
      organizationId: actor.organizationId,
      environmentId: environment.environmentId,
      environmentVersionId: environment.environmentVersionId,
      suiteVersionId: environment.suiteVersionId,
      failedVersionId: versions.v2,
    });
    const label = `v${versions.v2Number}`;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentName, agentName,
      environmentId: environment.environmentId, agentDefinitionId, ...versions,
    }, null, 2) });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const readAt = await test.step('open the environment', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENTS, exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(environmentName, { timeout: UI_READY });
      const first = readsVersions(page, environment.environmentId);
      await page.getByRole('row').filter({ hasText: environmentName }).getByText(environmentName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${environment.environmentId}\\b`), { timeout: UI_READY });
      const response = await first;
      const at = Date.now();
      expect(response.status()).toBe(200);
      expect(versionOf(await response.json() as Versions, versions.v2))
        .toEqual({ status: 'draft', is_default: false, preflight_status: 'failed' });
      return at;
    }, { timeout: 2 * UI_READY });

    const openVersions = async () => {
      await page.getByRole('button', { name: MORE_AGENT_ACTIONS, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: MANAGE_VERSIONS, exact: true }).click({ timeout: UI_READY });
    };
    const v2OnEnvironment = page.getByTestId(versionRow(versions.v2));

    await test.step('the environment lists v2 as failed', async () => {
      await openVersions();
      await expect(v2OnEnvironment.getByText(CHECK_FAILED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await page.keyboard.press('Escape');
      await expect(v2OnEnvironment).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('discard v2 on the agent\'s page', async () => {
      await page.getByRole('link', { name: VIEW_AGENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${agentDefinitionId}/overview`),
        { timeout: UI_READY },
      );
      await page.getByRole('tab', { name: 'Versions 2', exact: true }).click({ timeout: UI_READY });
      const entry = page.getByTestId(VERSION_ENTRY)
        .filter({ has: page.getByTestId(VERSION_LABEL).filter({ hasText: new RegExp(`^${label}$`) }) });
      await entry.getByRole('button', { name: DISCARD, exact: true }).click({ timeout: UI_READY });
      const discarded = page.waitForResponse((response) => response.request().method() === 'POST'
        && new URL(response.url()).pathname === discardPath(agentDefinitionId, versions.v2), { timeout: UI_READY });
      await page.getByRole('dialog').filter({ hasText: `${DISCARD} ${label}?` })
        .getByRole('button', { name: DISCARD, exact: true }).click({ timeout: UI_READY });
      const response = await discarded;
      expect(response.status(), await response.text()).toBe(200);
      await expect(entry.getByRole('button', { name: DISCARD, exact: true })).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: 4 * UI_READY });

    await test.step('back on the environment, v2 reads discarded', async () => {
      await page.getByRole('tab', { name: 'Environments 1', exact: true }).click({ timeout: UI_READY });
      const again = readsVersions(page, environment.environmentId);
      const elapsedMs = Date.now() - readAt;
      await testInfo.attach('elapsed', { contentType: 'application/json', body: JSON.stringify({
        elapsedMs, versionsFreshMs: VERSIONS_FRESH_MS, withinFreshWindow: elapsedMs < VERSIONS_FRESH_MS,
      }) });
      await page.getByRole('button', { name: OPEN, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${environment.environmentId}\\b`), { timeout: UI_READY });
      const response = await again;
      expect(response.status()).toBe(200);
      expect(versionOf(await response.json() as Versions, versions.v2))
        .toEqual({ status: 'discarded', is_default: false, preflight_status: 'discarded' });
      await openVersions();
      await expect(v2OnEnvironment.getByText(DISCARDED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(v2OnEnvironment.getByText(CHECK_FAILED, { exact: true })).toHaveCount(0);
      await testInfo.attach('environment-versions', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 3 * UI_READY });

    await test.step('storage: v2 is discarded and the environment stays finished on v1', async () => {
      const rows = await probe.pg<StoredVersion>(
        `SELECT r.preflight_status, j.agent_version_id::text AS default_version_id, j.state
           FROM simulate_harness_agent_version_runtime r, simulate_hosted_harness_job j
          WHERE r.agent_version_id = $1 AND j.id = $2`,
        [versions.v2, environment.environmentId],
      );
      await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
      expect(rows).toEqual([{ preflight_status: 'discarded', default_version_id: versions.v1, state: 'completed' }]);
    });
  },
);
