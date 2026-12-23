import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// GatewaySettingsSection.jsx TABS; the editor opens from OrgConfigSection.jsx.
const ORG_CONFIG_ROUTE = '/dashboard/gateway/settings?tab=org-config';
// agentcc/urls.py AgentccOrgConfigViewSet.active: null before the first save.
const ACTIVE_CONFIG = '/agentcc/org-configs/active/';
// AgentccGatewayViewSet.update_config, the save of OrgConfigEditor.jsx.
const UPDATE_CONFIG = /\/agentcc\/gateways\/[^/]+\/update-config\/$/;
const SWITCH_OFF_URL = '/agentcc/gateways/default/update-config/';
const BAD_ENTRY = '203.0.113.0/33';
// serializers/org_config.py ip_acl_error.
const REFUSAL = `The IP allow list has an entry that is not an IP address or CIDR range: '${BAD_ENTRY}'. Remove it, or enter it like 203.0.113.7 or 203.0.113.0/24.`;
const UI_READY = 60_000;

type Active = { result: { version: number; ip_acl: unknown } | null };

// Never save a usable list here: the organization is shared by every spec in
// the worker, and an allow list that is on would refuse their gateway calls.
test('GW-E2E-070: A gateway admin who mistypes an address in the IP allow list is told which entry is wrong', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-070',
    area: 'gateway',
    userGoal: 'A gateway admin who mistypes an address in the IP allow list is told which entry is wrong, and nothing is saved',
    steps: [
      'open Gateway settings, Org config, and edit the Security tab',
      'turn the IP list on and add an address range that does not exist to the allow list',
      'save',
    ],
    backendChecks: [
      'the save answers 400 and its message names the entry',
      'the active organization config keeps its version and IP list',
    ],
    browserChecks: [
      'the console shows the message that names the entry, and the editor stays open with the entry in it',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const active = async () => {
    const { result } = await actor.api.get<Active>(ACTIVE_CONFIG);
    return result && { version: result.version, ip_acl: result.ip_acl };
  };
  const before = await active();
  await testInfo.attach('active-config-before', {
    body: JSON.stringify({ organization: actor.organizationId, ...before }),
    contentType: 'application/json',
  });

  try {
    await page.goto(ORG_CONFIG_ROUTE);
    // "Create custom config" until the organization has saved one.
    await page.getByRole('button', { name: /^(Edit config|Create custom config)$/ }).click({ timeout: UI_READY });
    const editor = page.getByRole('dialog', { name: 'Edit organization config' });
    await editor.getByRole('tab', { name: 'Security', exact: true }).click({ timeout: UI_READY });
    await editor.getByRole('checkbox', { name: 'Enable IP ACL' }).check({ timeout: UI_READY });
    // The allow list's field comes before the deny list's; Enter adds the entry.
    const address = editor.getByPlaceholder('IP or CIDR').first();
    await address.fill(BAD_ENTRY);
    await address.press('Enter');
    await expect(editor.getByText(BAD_ENTRY, { exact: true })).toBeVisible({ timeout: UI_READY });

    const saved = page.waitForResponse(
      res => UPDATE_CONFIG.test(new URL(res.url()).pathname) && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await editor.getByRole('button', { name: 'Save and activate', exact: true }).click();
    const refused = await saved;
    expect(refused.request().postDataJSON()).toMatchObject({ ip_acl: { enabled: true, allow: [BAD_ENTRY] } });
    expect(refused.status()).toBe(400);
    expect((await refused.json()).message).toBe(REFUSAL);

    await expect(page.getByText(REFUSAL, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(editor.getByText(BAD_ENTRY, { exact: true })).toBeVisible();
    expect(await active()).toEqual(before);
  } finally {
    // Only when the refusal fails: a stored bad list would lock out the worker's other specs.
    if ((await active())?.version !== before?.version) {
      await actor.api.post(SWITCH_OFF_URL, { ip_acl: { enabled: false } });
    }
  }
});
