import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// GatewaySettingsSection.jsx TABS; the lists come from DenyListPanels.jsx.
const DENY_RULES_ROUTE = '/dashboard/gateway/settings?tab=deny-rules';
// agentcc/urls.py AgentccOrgConfigViewSet.active.
const ACTIVE_CONFIG = '/agentcc/org-configs/active/';
// AgentccGatewayViewSet.update_config, the save of useConfigPatch.js.
const UPDATE_CONFIG = /\/agentcc\/gateways\/[^/]+\/update-config\/$/;
const SEED_URL = '/agentcc/gateways/default/update-config/';
// views/gateway.py _CONFIG_CHANGED_MESSAGE.
const REFUSAL =
  'Someone else changed these settings after you opened them, so your change was not saved. Open the settings again to see the new values, then make your change.';
// DenyListPanels.jsx, the successMessage of its save.
const SAVED = 'Deny list saved';
const UI_READY = 60_000;

type Active = { result: { version: number } };

// Two tabs of one admin stand for two admins: the harness has no second user,
// and the server compares config versions, not people.
test('GW-E2E-073: An admin who edits a deny list that was changed meanwhile is told so, and the other change stays', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-073',
    area: 'gateway',
    userGoal: 'An admin who edits a deny list that was changed after they opened it is told so, and the other change stays',
    steps: [
      'open Gateway settings, Deny rules, in two tabs',
      'in the first tab, open the edit of a denied tool',
      'in the second tab, add another denied tool',
      'in the first tab, save the edit',
      'read the refusal, open the edit again and save it',
    ],
    backendChecks: [
      'the save from the first tab answers 409 and names the reason',
      'after it, the active organization config is still the version that the second tab saved, with the tool it added',
      'the second try stores the edit next to that tool',
    ],
    browserChecks: [
      'the first tab shows the refusal and no success message, closes the edit and shows the list with the added tool',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two page loads, three saves and the waits after each.
  test.setTimeout(420_000);
  // The tool policy stays off, so these names deny nothing to the worker's other specs.
  const name = `e2e-conflict-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const [kept, edited, renamed, added] = ['kept', 'edited', 'renamed', 'added'].map(tool => `${name}-${tool}`);

  const stored = async () => {
    const [row] = await probe.pg<{ version: number; deny: string[] }>(
      `SELECT version, tool_policy->'deny' AS deny FROM agentcc_org_config
       WHERE organization_id = $1 AND is_active AND NOT deleted`,
      [actor.organizationId],
    );
    return row;
  };
  const list = (tab: Page) => tab.getByTestId('deny-list-tool_policy.deny');
  const chips = (tab: Page) => tab.getByTestId(/^deny-chip-tool_policy\.deny-/);
  const saveIn = async (tab: Page, button: 'Save' | 'Add') => {
    const answer = tab.waitForResponse(
      res => UPDATE_CONFIG.test(new URL(res.url()).pathname) && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await list(tab).getByRole('button', { name: button, exact: true }).click();
    return answer;
  };
  const openEdit = async () => {
    await list(page).getByRole('button', { name: `Edit ${edited}`, exact: true }).click({ timeout: UI_READY });
    await list(page).getByLabel('Edit tool name').fill(renamed);
  };

  await actor.api.post(SEED_URL, { tool_policy: { enabled: false, deny: [kept, edited] } });
  const { result: seeded } = await actor.api.get<Active>(ACTIVE_CONFIG);
  await testInfo.attach('seeded-config', {
    body: JSON.stringify({ organization: actor.organizationId, version: seeded.version, name }),
    contentType: 'application/json',
  });

  const other = await page.context().newPage();
  await page.goto(DENY_RULES_ROUTE);
  await other.goto(DENY_RULES_ROUTE);
  await expect(chips(page)).toHaveText([kept, edited], { timeout: UI_READY });
  await expect(chips(other)).toHaveText([kept, edited], { timeout: UI_READY });

  await openEdit();

  await list(other).getByLabel('Add a tool name').fill(added);
  expect((await saveIn(other, 'Add')).status()).toBe(200);
  await expect(chips(other)).toHaveText([kept, edited, added], { timeout: UI_READY });
  const afterAdd = await stored();
  expect(afterAdd.deny).toEqual([kept, edited, added]);
  expect(afterAdd.version).not.toBe(seeded.version);

  const refused = await saveIn(page, 'Save');
  expect(refused.status()).toBe(409);
  expect((await refused.json()).message).toBe(REFUSAL);
  await expect(page.getByText(REFUSAL, { exact: true })).toBeVisible({ timeout: UI_READY });
  // Read once: a retried check would pass as soon as a success message had closed.
  expect(await page.getByText(SAVED, { exact: true }).count()).toBe(0);
  await expect(list(page).getByLabel('Edit tool name')).toHaveCount(0, { timeout: UI_READY });
  await expect(chips(page)).toHaveText([kept, edited, added], { timeout: UI_READY });
  expect(await stored()).toEqual(afterAdd);

  await openEdit();
  expect((await saveIn(page, 'Save')).status()).toBe(200);
  await expect(page.getByText(SAVED, { exact: true })).toBeVisible({ timeout: UI_READY });
  await expect(chips(page)).toHaveText([kept, renamed, added], { timeout: UI_READY });
  expect((await stored()).deny).toEqual([kept, renamed, added]);
});
