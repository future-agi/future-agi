import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { leaveEnvironmentCancelling } from './delete-cancelling-environment.seed';

// e2e/README.md: one browser action's first-paint budget.
const UI_READY = 60_000;
// frontend/src/layouts/dashboard/config-navigation.jsx: the sidebar links.
const NAV_ENVIRONMENTS = 'Environments';
const NAV_AGENTS = 'Agents';
// frontend/src/sections/simulate/environments/components/EnvironmentFilters.jsx: the list's search box.
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const AGENT_SEARCH = 'Search';
// frontend/src/sections/simulate/environments/myEnvironments.constants.js STATUS_META.cancelling and
// DELETE_DIALOG_COPY; components/environmentTableColumns.jsx and RowActionsMenu.jsx for the row menu.
const CANCELLING = 'Cancelling';
const ROW_ACTIONS = 'Row actions';
const DELETE = 'Delete';
const DELETE_TITLE = 'Delete environment?';
// frontend/src/api/simulate-environments/harnessEnvironments.js: GET lists, DELETE removes one.
const ENVIRONMENTS = '/simulate/api/harness-environments/';
// frontend/src/sections/agent-playground/connected/detail/AgentVersionsTab.jsx test ids, and environmentsLabel in
// frontend/src/sections/common/agents/versionLabels.js.
const VERSION_ENTRY = 'version-entry';
const VERSION_LABEL = 'version-label';
const RUNNING_IN = /^Running in \d+ environments?$/;
// futureagi/simulate/constants/hosted_harness.py USER_CANCELED and DELETE_CANCEL_REASON.
const USER_CANCELED = 'user_canceled';
const ENVIRONMENT_DELETED = 'environment_deleted';

type EnvironmentsPage = { count: number; results: { id: string; name: string }[] };
type JobRow = { id: string; state: string; cancel_reason: string | null; deleted: boolean; sandboxes: number };

test(
  'SIM-E2E-142: an environment deleted while it is still being cancelled leaves the list and its agent version\'s count',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-142',
      area: 'simulate',
      userGoal: 'A developer deletes an environment that is still being cancelled: it reads Cancelling until then, leaves the Environments list at once, and the agent\'s version no longer counts it. Not claimed: the count while a real sandbox is still being removed (the stack starts none).',
      steps: [
        'seed two environments that test one agent, one finished and one still being cancelled (lib/environment-seed.ts, delete-cancelling-environment.seed.ts)',
        'sign in through the sign-in page, open Environments from the sidebar and search for the two',
        'read Cancelling on the one being cancelled',
        'delete it from its row menu and confirm',
        'see it leave the list while the finished one stays',
        'open Agents from the sidebar, search for the agent, open it and its Versions tab',
      ],
      backendChecks: [
        'before: the environment is cleaning_up with cancel_reason user_canceled, and no attempt of either environment names a sandbox',
        'the page\'s DELETE answers 204 and the stored cancel_reason becomes environment_deleted; the finished environment is untouched',
        'the environments list for the search returns exactly the finished environment',
      ],
      browserChecks: [
        'the row reads Cancelling, then is gone from the list',
        'v1\'s entry on the agent\'s Versions tab reads Running in 1 environment',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Three docker exec seeds and the reads (60 s), then sign-in 2, the list 2, the delete 2 and the agent 3, each x
    // UI_READY.
    test.setTimeout(9 * UI_READY + 60_000);
    const token = `e2e-sim142-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `${token}-agent`;
    const finishedName = `${token}-finished`;
    const cancellingName = `${token}-stopping`;
    const scope = { organizationId: actor.organizationId, workspaceId: actor.workspaceId };

    const finished = seedEnvironment({ ...scope, name: finishedName, agentName, agentVersion: true });
    const cancelling = seedEnvironment({ ...scope, name: cancellingName, agentName: `${token}-spare` });
    const shared = leaveEnvironmentCancelling({
      organizationId: actor.organizationId,
      environmentId: cancelling.environmentId,
      agentVersionId: finished.agentVersionId!,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      ...scope, ...shared, agentName, agentVersionId: finished.agentVersionId,
      finished: { id: finished.environmentId, name: finishedName },
      cancelling: { id: cancelling.environmentId, name: cancellingName },
    }, null, 2) });

    const readJobs = async () => {
      const rows = await probe.pg<JobRow>(
        `SELECT j.id::text, j.state, j.cancel_reason, j.deleted,
                (SELECT count(*)::int FROM simulate_hosted_harness_attempt a
                  WHERE a.job_id = j.id AND coalesce(a.provider_ref, '') <> '') AS sandboxes
           FROM simulate_hosted_harness_job j WHERE j.id = ANY($1::uuid[])`,
        [[finished.environmentId, cancelling.environmentId]],
      );
      return new Map(rows.map((row) => [row.id, row]));
    };
    const untouched: JobRow = {
      id: finished.environmentId, state: 'completed', cancel_reason: null, deleted: false, sandboxes: 0,
    };

    await test.step('storage: one environment is finished, the other is still being cancelled', async () => {
      const before = await readJobs();
      await testInfo.attach('before', { contentType: 'application/json', body: JSON.stringify([...before.values()], null, 2) });
      expect(before.get(finished.environmentId)).toEqual(untouched);
      expect(before.get(cancelling.environmentId)).toEqual({
        id: cancelling.environmentId, state: 'cleaning_up', cancel_reason: USER_CANCELED, deleted: false, sandboxes: 0,
      });
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const finishedRow = page.getByRole('row').filter({ hasText: finishedName });
    const cancellingRow = page.getByRole('row').filter({ hasText: cancellingName });

    await test.step('the list shows the environment as Cancelling', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENTS, exact: true }).click({ timeout: UI_READY });
      const searched = page.waitForResponse((response) => {
        const url = new URL(response.url());
        return response.request().method() === 'GET' && url.pathname === ENVIRONMENTS
          && url.searchParams.get('search') === token;
      }, { timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(token, { timeout: UI_READY });
      expect((await searched).status()).toBe(200);
      await expect(finishedRow).toBeVisible({ timeout: UI_READY });
      await expect(cancellingRow.getByText(CANCELLING, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('delete it from its row menu; it leaves the list and the finished one stays', async () => {
      await cancellingRow.getByRole('button', { name: ROW_ACTIONS, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: DELETE, exact: true }).click({ timeout: UI_READY });
      const dialog = page.getByRole('dialog').filter({ hasText: DELETE_TITLE });
      await expect(dialog).toContainText(cancellingName, { timeout: UI_READY });
      const deleted = page.waitForResponse((response) => response.request().method() === 'DELETE'
        && new URL(response.url()).pathname === `${ENVIRONMENTS}${cancelling.environmentId}/`, { timeout: UI_READY });
      await dialog.getByRole('button', { name: DELETE, exact: true }).click({ timeout: UI_READY });
      expect((await deleted).status()).toBe(204);
      await expect(cancellingRow).toHaveCount(0, { timeout: UI_READY });
      await expect(finishedRow).toBeVisible();
      await testInfo.attach('list-after', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 2 * UI_READY });

    await test.step('storage and api: the delete is recorded and the search returns only the finished one', async () => {
      const after = await readJobs();
      const list = await actor.api.get<EnvironmentsPage>(ENVIRONMENTS, { search: token, page: 1, limit: 25 });
      await testInfo.attach('after', { contentType: 'application/json', body: JSON.stringify({ rows: [...after.values()], list }, null, 2) });
      expect(after.get(cancelling.environmentId)?.cancel_reason).toBe(ENVIRONMENT_DELETED);
      expect(after.get(finished.environmentId)).toEqual(untouched);
      expect(list.results.map(({ id, name }) => ({ id, name }))).toEqual([
        { id: finished.environmentId, name: finishedName },
      ]);
    });

    await test.step('the agent\'s Versions tab counts one environment on v1', async () => {
      await page.getByRole('navigation').getByRole('link', { name: NAV_AGENTS, exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(AGENT_SEARCH).fill(agentName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: agentName }).getByText(agentName, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(
        (url) => url.pathname.endsWith(`/agents/connected/${shared.agentDefinitionId}/overview`),
        { timeout: UI_READY },
      );
      await page.getByRole('tab', { name: 'Versions 1', exact: true }).click({ timeout: UI_READY });
      const v1 = page.getByTestId(VERSION_ENTRY)
        .filter({ has: page.getByTestId(VERSION_LABEL).filter({ hasText: /^v1$/ }) });
      await expect(v1.getByText(RUNNING_IN)).toHaveText('Running in 1 environment', { timeout: UI_READY });
      await testInfo.attach('agent-versions', { body: await page.screenshot(), contentType: 'image/png' });
    }, { timeout: 3 * UI_READY });
  },
);
