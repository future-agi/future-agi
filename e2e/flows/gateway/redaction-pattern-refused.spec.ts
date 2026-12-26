import { test, expect } from '../../lib/licensed-customer';
import { flowAnnotation } from '../../lib/flow-meta';

// GatewaySettingsSection.jsx TABS; the editor opens from OrgConfigSection.jsx.
const ORG_CONFIG_ROUTE = '/dashboard/gateway/settings?tab=org-config';
// agentcc/urls.py AgentccOrgConfigViewSet.active: null before the first save.
const ACTIVE_CONFIG = '/agentcc/org-configs/active/';
// AgentccGatewayViewSet.update_config, the save of OrgConfigEditor.jsx.
const UPDATE_CONFIG = /\/agentcc\/gateways\/[^/]+\/update-config\/$/;
const NAME = 'card-number';
// Lookahead: common in other regex engines, refused by the gateway's.
const PATTERN = String.raw`\d{16}(?!\d)`;
// serializers/org_config.py privacy_patterns_error.
const REFUSAL = `Redaction pattern '${NAME}' cannot run on the gateway: pattern uses lookaround or a backreference unsupported by Go. Correct it or remove it.`;
const UI_READY = 60_000;

type Active = { result: { version: number; privacy: unknown } | null };

// The licensed customer, since data masking is locked for any other organization.
test('GW-E2E-071: A gateway admin who adds a redaction pattern the gateway cannot run is told which pattern is wrong', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-071',
    area: 'gateway',
    userGoal: 'A gateway admin who adds a redaction pattern the gateway cannot run is told which pattern is wrong, and nothing is saved',
    steps: [
      'open Gateway settings, Org config, and edit the Security tab as a licensed customer',
      'turn privacy mode on and add a pattern with a lookahead',
      'save',
    ],
    backendChecks: [
      'the save answers 400 and its message names the pattern',
      'the active organization config keeps its version and privacy settings',
    ],
    browserChecks: [
      'the console shows the message that names the pattern, and the editor stays open with the pattern in it',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const active = async () => {
    const { result } = await actor.api.get<Active>(ACTIVE_CONFIG);
    return result && { version: result.version, privacy: result.privacy };
  };
  const before = await active();
  await testInfo.attach('active-config-before', {
    body: JSON.stringify({ organization: actor.organizationId, ...before }),
    contentType: 'application/json',
  });

  await page.goto(ORG_CONFIG_ROUTE);
  // "Create custom config" until the organization has saved one.
  await page.getByRole('button', { name: /^(Edit config|Create custom config)$/ }).click({ timeout: UI_READY });
  const editor = page.getByRole('dialog', { name: 'Edit organization config' });
  await editor.getByRole('tab', { name: 'Security', exact: true }).click({ timeout: UI_READY });
  await editor.getByRole('checkbox', { name: 'Enable privacy mode' }).check({ timeout: UI_READY });
  await editor.getByPlaceholder('Pattern name').fill(NAME);
  await editor.getByPlaceholder('Regex pattern').fill(PATTERN);
  await editor.getByPlaceholder('Regex pattern').press('Enter');
  await expect(editor.getByText(PATTERN, { exact: true })).toBeVisible({ timeout: UI_READY });

  const saved = page.waitForResponse(
    res => UPDATE_CONFIG.test(new URL(res.url()).pathname) && res.request().method() === 'POST',
    { timeout: UI_READY },
  );
  await editor.getByRole('button', { name: 'Save and activate', exact: true }).click();
  const refused = await saved;
  expect(refused.request().postDataJSON()).toMatchObject({
    privacy: { enabled: true, redact_patterns: [{ name: NAME, pattern: PATTERN }] },
  });
  expect(refused.status()).toBe(400);
  expect((await refused.json()).message).toBe(REFUSAL);

  await expect(page.getByText(REFUSAL, { exact: true })).toBeVisible({ timeout: UI_READY });
  await expect(editor.getByText(PATTERN, { exact: true })).toBeVisible();
  expect(await active()).toEqual(before);
});
