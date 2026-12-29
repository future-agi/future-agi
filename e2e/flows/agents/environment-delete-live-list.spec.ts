import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { putEnvironmentOnAgent } from './environment-delete-live-list.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/hooks/useEnvironmentStatusSocket.ts: the list refetches 250 ms after an event and has no poll while its
// socket is connected; ENVIRONMENTS_TABLE_STALE_TIME_MS there keeps it fresh for 60 s.
const LIVE_UPDATE = 30_000;
// frontend/src/hooks/useEpochSocket.ts openAuthenticatedSocket.
const UPDATES_SOCKET = '/ws/simulation-updates/';
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar links.
const NAV_ENVIRONMENTS = 'Environments';
const NAV_AGENTS = 'Agents';
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx: the list's search box.
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const AGENT_SEARCH = 'Search';
// frontend/src/sections/simulate/environments/components/environmentTableColumns.jsx, RowActionsMenu.jsx and
// myEnvironments.constants.js DELETE_DIALOG_COPY.
const ROW_ACTIONS = 'Row actions';
const DELETE = 'Delete';
const DELETE_TITLE = 'Delete environment?';
// frontend/src/sections/simulate/environments/workspace/WorkspaceHeader.jsx and RenameEnvironmentForm.tsx.
const RENAME = 'Rename environment';
const SAVE = 'Save';
// frontend/src/api/simulate-environments/harnessEnvironments.js: GET lists, DELETE and PATCH {name} act on one.
const ENVIRONMENTS = '/simulate/api/harness-environments/';
const environmentPath = (id: string) => `${ENVIRONMENTS}${id}/`;
// frontend/src/sections/agent-playground/connected/detail/AgentEnvironmentsTab.jsx: each row's Testing cell.
const testing = (id: string) => `testing-${id}`;

type EnvironmentsPage = { count: number; results: { id: string; name: string }[] };
type JobRow = { id: string; name: string; deleted: boolean };

const environmentRow = (page: Page, name: string) => page.getByRole('row').filter({ hasText: name });

async function searchEnvironments(page: Page, search: string): Promise<EnvironmentsPage> {
  const searched = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return response.request().method() === 'GET' && url.pathname === ENVIRONMENTS
      && url.searchParams.get('search') === search;
  }, { timeout: UI_READY });
  await page.getByPlaceholder(ENV_SEARCH).fill(search, { timeout: UI_READY });
  const response = await searched;
  const raw = await response.text();
  expect(response.status(), raw).toBe(200);
  return JSON.parse(raw) as EnvironmentsPage;
}

test(
  'AGENT-E2E-038: an environment deleted in one window leaves the list open in another, and the agent page shows what is left',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-038',
      area: 'agents',
      userGoal: 'A developer who deletes one of an agent\'s environments and renames the other sees it on every page they have open, the agent\'s Environments tab included, without reloading. One person in two windows; not claimed: a second person\'s browser.',
      steps: [
        'seed two finished environments that test one agent (lib/environment-seed.ts, environment-delete-live-list.seed.ts)',
        'sign in through the sign-in page, open Environments from the sidebar and search for the two',
        'open a second window, sign in through the sign-in page, open Environments from the sidebar and search for the two',
        'in the second window, delete one environment from its row menu',
        'without touching the first window, see that row leave its list',
        'in the second window, open the other environment and rename it',
        'open Agents from the sidebar, search for the agent, open it and its Environments tab',
      ],
      backendChecks: [
        'the page\'s DELETE answers 204 and its PATCH {name} answers 200',
        'Postgres: the deleted environment is soft-deleted, the other one is not and has the new name',
        'the environments list for the agent returns exactly the renamed environment',
      ],
      browserChecks: [
        'the deleted row leaves the first window\'s list within 30 s with no action there, and the other row stays',
        'the agent\'s tab reads Environments 1 and lists the renamed environment, not the deleted one',
      ],
    }),
  },
  async ({ browser, page, actor, probe }, testInfo) => {
    test.setTimeout(13 * UI_READY + LIVE_UPDATE + 60_000);
    const token = `e2e-agent38-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `${token}-agent`;
    const goneName = `${token}-gone`;
    const keptName = `${token}-kept`;
    const renamed = `${token}-renamed`;
    const scope = { organizationId: actor.organizationId, workspaceId: actor.workspaceId };

    const gone = seedEnvironment({ ...scope, name: goneName, agentName, agentVersion: true });
    const kept = seedEnvironment({ ...scope, name: keptName, agentName: `${token}-spare` });
    const shared = putEnvironmentOnAgent({
      organizationId: actor.organizationId,
      environmentId: kept.environmentId,
      agentVersionId: gone.agentVersionId!,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      ...scope, ...shared, agentName, agentVersionId: gone.agentVersionId,
      gone: { id: gone.environmentId, name: goneName }, kept: { id: kept.environmentId, name: keptName, renamed },
    }, null, 2) });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('first window: the list shows both environments and is connected for updates', async () => {
      const socket = page.waitForEvent('websocket', {
        predicate: (one) => new URL(one.url()).pathname === UPDATES_SOCKET,
        timeout: UI_READY,
      });
      await page.getByRole('link', { name: NAV_ENVIRONMENTS, exact: true }).click({ timeout: UI_READY });
      const listed = await searchEnvironments(page, token);
      expect(listed.results.map((row) => row.id).sort()).toEqual([gone.environmentId, kept.environmentId].sort());
      await expect(environmentRow(page, goneName)).toBeVisible({ timeout: UI_READY });
      await expect(environmentRow(page, keptName)).toBeVisible({ timeout: UI_READY });
      await socket;
    }, { timeout: 2 * UI_READY });

    const secondContext = await browser.newContext({ baseURL: E2E.appUrl });
    try {
      const second = await test.step('open Environments in a second window and find the same two', async () => {
        const other = await secondContext.newPage();
        await signInThroughPage(other, actor, { timeout: UI_READY });
        await expect(other).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
        await other.getByRole('link', { name: NAV_ENVIRONMENTS, exact: true }).click({ timeout: UI_READY });
        await searchEnvironments(other, token);
        await expect(environmentRow(other, goneName)).toBeVisible({ timeout: UI_READY });
        return other;
      }, { timeout: 3 * UI_READY });

      await test.step('second window: delete one environment', async () => {
        await environmentRow(second, goneName).getByRole('button', { name: ROW_ACTIONS, exact: true })
          .click({ timeout: UI_READY });
        await second.getByRole('menuitem', { name: DELETE, exact: true }).click({ timeout: UI_READY });
        const dialog = second.getByRole('dialog').filter({ hasText: DELETE_TITLE });
        await expect(dialog).toContainText(goneName, { timeout: UI_READY });
        const deleted = second.waitForResponse((response) => response.request().method() === 'DELETE'
          && new URL(response.url()).pathname === environmentPath(gone.environmentId), { timeout: UI_READY });
        await dialog.getByRole('button', { name: DELETE, exact: true }).click({ timeout: UI_READY });
        expect((await deleted).status()).toBe(204);
      }, { timeout: UI_READY });

      await test.step('first window: the deleted row leaves the list with no action there', async () => {
        await expect(environmentRow(page, goneName)).toHaveCount(0, { timeout: LIVE_UPDATE });
        await expect(environmentRow(page, keptName)).toBeVisible();
        await testInfo.attach('first-window', { body: await page.screenshot(), contentType: 'image/png' });
      }, { timeout: LIVE_UPDATE + 10_000 });

      await test.step('second window: rename the other environment', async () => {
        await environmentRow(second, keptName).getByText(keptName, { exact: true }).click({ timeout: UI_READY });
        await expect(second).toHaveURL(new RegExp(`/environments/${kept.environmentId}\\b`), { timeout: UI_READY });
        await second.getByRole('button', { name: RENAME, exact: true }).click({ timeout: UI_READY });
        const dialog = second.getByRole('dialog').filter({ hasText: RENAME });
        await dialog.getByRole('textbox').fill(renamed, { timeout: UI_READY });
        const saved = second.waitForResponse((response) => response.request().method() === 'PATCH'
          && new URL(response.url()).pathname === environmentPath(kept.environmentId), { timeout: UI_READY });
        await dialog.getByRole('button', { name: SAVE, exact: true }).click({ timeout: UI_READY });
        const response = await saved;
        expect(response.request().postDataJSON()).toEqual({ name: renamed });
        expect(response.status(), await response.text()).toBe(200);
        await expect(dialog).toHaveCount(0, { timeout: UI_READY });
      }, { timeout: 2 * UI_READY });

      await test.step('second window: the agent\'s Environments tab lists only the renamed environment', async () => {
        await second.getByRole('navigation').getByRole('link', { name: NAV_AGENTS, exact: true }).click({ timeout: UI_READY });
        await second.getByPlaceholder(AGENT_SEARCH).fill(agentName, { timeout: UI_READY });
        await second.getByRole('row').filter({ hasText: agentName }).getByText(agentName, { exact: true })
          .click({ timeout: UI_READY });
        await second.getByRole('tab', { name: 'Environments 1', exact: true }).click({ timeout: UI_READY });
        await expect(second).toHaveURL(
          (url) => url.pathname.endsWith(`/agents/connected/${shared.agentDefinitionId}/environments`),
          { timeout: UI_READY },
        );
        await expect(second.getByTestId(testing(kept.environmentId))).toHaveText('v1', { timeout: UI_READY });
        await expect(second.getByText(renamed, { exact: true })).toBeVisible({ timeout: UI_READY });
        await expect(second.getByTestId(testing(gone.environmentId))).toHaveCount(0);
        await testInfo.attach('agent-environments', { body: await second.screenshot(), contentType: 'image/png' });
      }, { timeout: 3 * UI_READY });
    } finally {
      await secondContext.close();
    }

    await test.step('storage and api: one environment is deleted, the other renamed and still the agent\'s', async () => {
      const rows = await probe.pg<JobRow>(
        'SELECT id::text, name, deleted FROM simulate_hosted_harness_job WHERE id = ANY($1::uuid[])',
        [[gone.environmentId, kept.environmentId]],
      );
      const list = await actor.api.get<EnvironmentsPage>(ENVIRONMENTS, {
        agent_definition_id: shared.agentDefinitionId, page: 1, limit: 100,
      });
      await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify({ rows, list }, null, 2) });
      const byId = new Map(rows.map((row) => [row.id, row]));
      expect(byId.get(gone.environmentId)).toEqual({ id: gone.environmentId, name: goneName, deleted: true });
      expect(byId.get(kept.environmentId)).toEqual({ id: kept.environmentId, name: renamed, deleted: false });
      expect(list.results.map(({ id, name }) => ({ id, name }))).toEqual([{ id: kept.environmentId, name: renamed }]);
    });
  },
);
