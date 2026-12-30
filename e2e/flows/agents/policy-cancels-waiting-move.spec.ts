import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedStoppedFirstBuild } from '../simulate/first-build-newer-version.seed';
import { leaveMoveWaiting } from './policy-cancels-waiting-move.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar's "Agents" link.
const NAV_AGENTS = 'Agents';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const AGENT_SEARCH = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx: a row's cells and buttons. The
// policy texts are policyLabel in environmentPolicy.js.
const testing = (id: string) => `testing-${id}`;
const policy = (id: string) => `policy-${id}`;
const FOLLOW_PRODUCTION = 'Follow production';
const OPEN = 'Open';
const PINNED_TO_V1 = 'Default v1';
const FOLLOWING_V1 = 'Following production (v1)';
// frontend/src/sections/simulate/environments/workspace/overview/overview.constants.js AGENT_SUMMARY_COPY: the agent's
// menu and its versions drawer (workspace/agents/AgentVersionsPanel.jsx, one row per version).
const MORE_AGENT_ACTIONS = 'More agent actions';
const MANAGE_VERSIONS = 'Manage versions';
const versionRow = (id: string) => `agent-version-${id}`;
// frontend/src/sections/simulate/environments/workspace/agents/agents.constants.ts activation.superseded and
// .validating: why a checked version is not the default.
const DROPPED = 'Not made default: a later change is already the default';
const WAITING = 'Becomes the default once it passes a check with this environment';
// frontend/src/utils/axios.js environmentAgentPolicy and frontend/src/api/simulate-environments/versions.js
// versionsPath.
const policyPath = (id: string) => `/simulate/api/harness-environments/${id}/agent-policy/`;
const versionsPath = (id: string) => `/simulate/api/harness-environments/${id}/versions/`;

type AgentVersionItem = { id: string; is_default: boolean; activation_outcome: string | null };
type PolicyAnswer = { policy: string; agent_version: { id: string } | null };
type StoredState = { default_version_id: string; policy: string | null; waiting_moves: string[] };

test(
  'AGENT-E2E-042: following production or pinning an environment cancels the agent move still waiting on its check',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-042',
      area: 'agents',
      userGoal: 'A developer asks for v2 as an environment\'s default, then changes their mind while v2 is still being checked and presses Follow production: the environment stays on v1 and v2 no longer waits to take over. Pinning the environment does the same. Not claimed: the check finishing afterwards (the stack starts no sandbox; backend tests cover it).',
      steps: [
        'seed a finished environment on v1 with a move to v2 waiting on its check (lib/environment-seed.ts, flows/simulate/first-build-newer-version.seed.ts, policy-cancels-waiting-move.seed.ts)',
        'sign in through the sign-in page, open Agents from the sidebar, search for the agent and open it',
        'on its Environments tab, press Follow production',
        'open the environment from the row, then More agent actions and Manage versions',
        'ask for v2 again with the same seed, then pin the environment through the API',
      ],
      backendChecks: [
        'before each choice: one check of the environment still carries the move to v2, and v2 reads validating',
        'the page\'s POST {policy: follow} answers 200, and the API\'s POST {policy: pinned} answers with v1',
        'after each choice: no check carries a move, v2 reads superseded, and the environment\'s default is still v1',
      ],
      browserChecks: [
        'the row reads Default v1, then Following production (v1), and still tests v1',
        'v2\'s row in the drawer says a later change is the default, not that v2 becomes the default after its check',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Four docker exec seeds and the reads (90 s), then sign-in 2, the agent 3, the follow 2 and the drawer 3, each x
    // UI_READY.
    test.setTimeout(10 * UI_READY + 90_000);
    const token = `e2e-agent42-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const environmentName = `${token}-env`;
    const agentName = `${token}-agent`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name: environmentName,
      agentName,
      agentVersion: true,
    });
    const { environmentId } = environment;
    const versions = seedStoppedFirstBuild({ organizationId: actor.organizationId, environmentId });
    const askForV2 = () => leaveMoveWaiting({
      organizationId: actor.organizationId,
      environmentId,
      environmentVersionId: environment.environmentVersionId,
      suiteVersionId: environment.suiteVersionId,
      nextVersionId: versions.v2,
    });
    const first = askForV2();
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentName, agentName, environmentId,
      ...versions, ...first,
    }, null, 2) });

    const readState = async (name: string) => {
      const [stored] = await probe.pg<StoredState>(
        `SELECT j.agent_version_id::text AS default_version_id,
                j.payload #>> '{metadata,agent_policy}' AS policy,
                ARRAY(SELECT c.payload #>> '{metadata,validation_move,agent_version_id}'
                        FROM simulate_hosted_harness_job c
                       WHERE c.environment_id = j.id
                         AND c.payload #>> '{metadata,validation_move,agent_version_id}' IS NOT NULL) AS waiting_moves
           FROM simulate_hosted_harness_job j WHERE j.id = $1`,
        [environmentId],
      );
      const listed = await actor.api.get<{ agent: AgentVersionItem[] }>(versionsPath(environmentId));
      const v2 = listed.agent.find((one) => one.id === versions.v2);
      await testInfo.attach(name, { contentType: 'application/json', body: JSON.stringify({ stored, v2 }, null, 2) });
      return { stored, v2: { is_default: v2?.is_default, outcome: v2?.activation_outcome } };
    };

    await test.step('before: the move to v2 waits on its check', async () => {
      expect(await readState('waiting-before-follow')).toEqual({
        stored: { default_version_id: versions.v1, policy: null, waiting_moves: [versions.v2] },
        v2: { is_default: false, outcome: 'validating' },
      });
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the agent\'s Environments tab: the environment is on v1', async () => {
      await page.getByRole('navigation').getByRole('link', { name: NAV_AGENTS, exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(AGENT_SEARCH).fill(agentName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: agentName }).getByText(agentName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${first.agentDefinitionId}/overview`),
        { timeout: UI_READY },
      );
      await page.getByRole('tab', { name: 'Environments 1', exact: true }).click({ timeout: UI_READY });
      await expect(page.getByTestId(policy(environmentId))).toHaveText(PINNED_TO_V1, { timeout: UI_READY });
      await expect(page.getByTestId(testing(environmentId))).toHaveText('v1');
    }, { timeout: 3 * UI_READY });

    await test.step('press Follow production', async () => {
      const answered = page.waitForResponse((response) => response.request().method() === 'POST'
        && new URL(response.url()).pathname === policyPath(environmentId), { timeout: UI_READY });
      await page.getByRole('button', { name: FOLLOW_PRODUCTION, exact: true }).click({ timeout: UI_READY });
      const response = await answered;
      expect(response.request().postDataJSON()).toEqual({ policy: 'follow' });
      expect(response.status(), await response.text()).toBe(200);
      await expect(page.getByTestId(policy(environmentId))).toHaveText(FOLLOWING_V1, { timeout: UI_READY });
      await expect(page.getByTestId(testing(environmentId))).toHaveText('v1');
      await testInfo.attach('agent-environments', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 2 * UI_READY });

    await test.step('the environment says v2 was passed over, not that it will take over', async () => {
      await page.getByRole('button', { name: OPEN, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${environmentId}\\b`), { timeout: UI_READY });
      await page.getByRole('button', { name: MORE_AGENT_ACTIONS, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: MANAGE_VERSIONS, exact: true }).click({ timeout: UI_READY });
      const v2 = page.getByTestId(versionRow(versions.v2));
      await expect(v2.getByText(DROPPED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(v2.getByText(WAITING, { exact: true })).toHaveCount(0);
      await testInfo.attach('environment-versions', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 3 * UI_READY });

    await test.step('storage and api: following production dropped the move', async () => {
      expect(await readState('after-follow')).toEqual({
        stored: { default_version_id: versions.v1, policy: 'follow', waiting_moves: [] },
        v2: { is_default: false, outcome: 'superseded' },
      });
    });

    await test.step('ask for v2 again, then pin the environment: the move is dropped again', async () => {
      const second = askForV2();
      await testInfo.attach('asked-again', { contentType: 'application/json', body: JSON.stringify(second) });
      expect(await readState('waiting-before-pin')).toEqual({
        stored: { default_version_id: versions.v1, policy: 'follow', waiting_moves: [versions.v2] },
        v2: { is_default: false, outcome: 'validating' },
      });
      const pinned = await actor.api.post<PolicyAnswer>(policyPath(environmentId), { policy: 'pinned' });
      expect(pinned).toMatchObject({ policy: 'pinned', agent_version: { id: versions.v1 } });
      expect(await readState('after-pin')).toEqual({
        stored: { default_version_id: versions.v1, policy: 'pinned', waiting_moves: [] },
        v2: { is_default: false, outcome: 'superseded' },
      });
    });
  },
);
