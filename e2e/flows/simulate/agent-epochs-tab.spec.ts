// Epoch is Enterprise-only: the licensed customer's org may use it, an ordinary org gets 402
// (harness/licensed-customer.spec.ts, SET-E2E-009).
import { test, expect } from '../../lib/licensed-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedAgentEpochsJourney } from '../../lib/simulate-seed';
import { exactPath } from '../../lib/url';

// Browser-side waits: one navigation's first paint or one filter read.
const UI_READY = 60_000;

// Pinned routes:
// - Agent overview / epochs tabs: frontend/src/sections/agent-playground/connected/detail/agentDetailTabs.js
// - Epoch list API: futureagi/simulate/views/agent_fix.py (GET /simulate/api/agent-fix-runs/?agent_definition_id=...)
// - New epoch preset drawer: frontend/src/sections/simulate/epochs/NewEpochDrawer.tsx
const agentTabPath = (agentId: string, tab: 'overview' | 'epochs') =>
  `/dashboard/agents/connected/${agentId}/${tab}`;

test('SIM-E2E-066: a developer views an agent\'s scoped Epochs tab, opens New epoch with the agent pre-selected, and sees hosted agents disabled with a reason', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-066',
    area: 'simulate',
    userGoal: 'A developer opens a connected agent\'s Epochs tab to view only that agent\'s Epochs grouped by environment, launches New epoch with the agent pre-selected and agent picker hidden, and sees a clear disabled reason on a hosted agent',
    steps: [
      'open the code agent\'s Overview page and click the Epochs tab',
      'verify only this agent\'s Epochs render across its environments, without the other agent\'s Epoch',
      'filter by one environment and reset to All environments',
      'click New epoch and verify the agent picker is hidden with the agent pre-selected and main environment loaded',
      'open the hosted Vapi agent\'s Epochs tab, verify its empty state, and click New epoch to verify Run Epoch is disabled with a clear reason',
    ],
    backendChecks: [
      'GET /simulate/api/agent-fix-runs/?agent_definition_id=<codeAgentId> returns only the code agent\'s two seeded Epochs and its two environments, excluding the other workspace agent\'s Epoch',
      'GET /simulate/api/agent-fix-runs/?agent_definition_id=<hostedAgentId> returns an empty list with count 0',
    ],
    browserChecks: [
      'the Epochs tab opens /dashboard/agents/connected/<agentId>/epochs and hides the redundant Agent column',
      'the table groups the agent\'s Epochs under their two environments, shows Limited validation and the Pull request link on the ready Epoch, and never renders the other agent\'s Epoch',
      'clicking New epoch on the code agent opens the drawer with no Agent combobox, displays the preset agent summary, and loads the main environment\'s launch setup',
      'clicking New epoch on the hosted Vapi agent opens the drawer with no Agent combobox, shows the runs-outside-Future-AGI explanation, and keeps Run Epoch disabled',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // 5 browser/API steps × 60s + 60s headroom = 360s
  test.setTimeout(360_000);

  const seed = seedAgentEpochsJourney({
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  await testInfo.attach('seeded', {
    body: JSON.stringify({ organizationId: actor.organizationId, ...seed }),
    contentType: 'application/json',
  });

  await test.step('api: check 1, backend scopes agent-fix-runs strictly by agent_definition_id', async () => {
    const codeList = await actor.api.get<{
      count: number;
      results: { id: string; environment_id: string }[];
      environments: { id: string; name: string }[];
    }>(`/simulate/api/agent-fix-runs/?agent_definition_id=${seed.codeAgentId}`);
    expect(codeList.count).toBe(2);
    expect(new Set(codeList.results.map((r) => r.id))).toEqual(
      new Set([seed.epochAId, seed.epochBId]),
    );
    expect(codeList.results.map((r) => r.id)).not.toContain(seed.otherEpochId);
    expect(new Set(codeList.environments.map((e) => e.id))).toEqual(
      new Set([seed.envAId, seed.envBId]),
    );

    const hostedList = await actor.api.get<{
      count: number;
      results: unknown[];
      environments: unknown[];
    }>(`/simulate/api/agent-fix-runs/?agent_definition_id=${seed.hostedAgentId}`);
    expect(hostedList.count).toBe(0);
    expect(hostedList.results).toEqual([]);
    expect(hostedList.environments).toEqual([]);
  });

  const table = page.getByRole('table', { name: 'Epochs' });

  await test.step('ui: check 2, open code agent Epochs tab and verify scoped grouped rows', async () => {
    await page.goto(agentTabPath(seed.codeAgentId, 'overview'));
    const epochsTab = page.getByRole('tab', { name: 'Epochs' });
    await expect(epochsTab).toBeVisible({ timeout: UI_READY });
    await epochsTab.click();
    await expect(page).toHaveURL(exactPath(agentTabPath(seed.codeAgentId, 'epochs')), { timeout: UI_READY });

    await expect(table.getByTestId(`epoch-group-${seed.envAId}`)).toContainText(seed.envAName, { timeout: UI_READY });
    await expect(table.getByTestId(`epoch-group-${seed.envBId}`)).toContainText(seed.envBName, { timeout: UI_READY });
    await expect(table.getByTestId(`epoch-${seed.epochAId}`)).toBeVisible({ timeout: UI_READY });
    await expect(table.getByTestId(`epoch-${seed.epochBId}`)).toBeVisible({ timeout: UI_READY });
    // Strict scoping: other agent's epoch and environment never render.
    await expect(table.getByTestId(`epoch-${seed.otherEpochId}`)).toHaveCount(0);
    await expect(table.getByText(seed.otherEnvName)).toHaveCount(0);
    // Agent column is omitted on the single-agent tab; Limited validation and Pull request link show on epochA.
    await expect(table.getByRole('columnheader', { name: 'Agent' })).toHaveCount(0);
    await expect(table.getByTestId(`epoch-${seed.epochAId}`)).toContainText('Limited validation');
    await expect(
      table.getByTestId(`epoch-${seed.epochAId}`).getByRole('link', { name: 'Pull request' }),
    ).toHaveAttribute('href', 'https://github.com/acme/rebooking-assistant/pull/143');
  }, { timeout: UI_READY });

  await test.step('ui: check 3, narrow by environment and reset to All environments', async () => {
    const envSelect = page.getByRole('combobox', { name: 'Environment' });
    await envSelect.click();
    await page.getByRole('option', { name: seed.envAName, exact: true }).click();
    await expect(table.getByTestId(`epoch-${seed.epochAId}`)).toBeVisible({ timeout: UI_READY });
    await expect(table.getByTestId(`epoch-${seed.epochBId}`)).toHaveCount(0);

    await envSelect.click();
    await page.getByRole('option', { name: 'All environments', exact: true }).click();
    await expect(table.getByTestId(`epoch-${seed.epochAId}`)).toBeVisible({ timeout: UI_READY });
    await expect(table.getByTestId(`epoch-${seed.epochBId}`)).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 4, New epoch opens with code agent pre-selected and picker hidden', async () => {
    await page.getByTestId('agent-epochs-new-button').click();
    const drawer = page.getByRole('dialog').filter({ has: page.getByText('New epoch', { exact: true }) });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByRole('combobox', { name: 'Agent' })).toHaveCount(0);
    await expect(drawer.getByTestId('new-epoch-preset-agent')).toContainText(seed.codeAgentName, { timeout: UI_READY });
    await expect(drawer.getByTestId('new-epoch-preset-agent')).toContainText(
      `runs in ${seed.envAName}`,
      { timeout: UI_READY },
    );
    await expect(drawer.getByRole('button', { name: 'Choose cases' })).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByRole('button', { name: 'Run Epoch', exact: true })).toBeEnabled({ timeout: UI_READY });
    await drawer.getByRole('button', { name: 'Cancel' }).click();
    await expect(drawer).toHaveCount(0);
  }, { timeout: UI_READY });

  await test.step('ui: check 5, hosted Vapi agent shows empty state and New epoch disables Run Epoch with reason', async () => {
    await page.goto(agentTabPath(seed.hostedAgentId, 'epochs'));
    await expect(page.getByText('No epochs for this agent yet', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(/This agent runs on Vapi outside Future AGI/)).toBeVisible({ timeout: UI_READY });

    await page.getByTestId('agent-epochs-new-button').click();
    const drawer = page.getByRole('dialog').filter({ has: page.getByText('New epoch', { exact: true }) });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByRole('combobox', { name: 'Agent' })).toHaveCount(0);
    await expect(drawer.getByTestId('new-epoch-preset-agent')).toContainText(seed.hostedAgentName, { timeout: UI_READY });
    await expect(drawer.getByTestId('new-epoch-not-editable')).toContainText(
      `${seed.hostedAgentName} runs outside Future AGI, so an epoch can't change it yet.`,
      { timeout: UI_READY },
    );
    await expect(drawer.getByRole('button', { name: 'Run Epoch', exact: true })).toBeDisabled({ timeout: UI_READY });
  }, { timeout: UI_READY });
});
