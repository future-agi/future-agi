// Turning audit export on needs Audit Logs: the licensed customer's org has it (lib/licensed-customer.ts).
import { test, expect } from '../../lib/licensed-customer';
import { flowAnnotation } from '../../lib/flow-meta';

// GatewaySettingsSection.jsx TABS; the editor opens from OrgConfigSection.jsx.
const ORG_CONFIG_ROUTE = '/dashboard/gateway/settings?tab=org-config';
// agentcc/urls.py: AgentccOrgConfigViewSet.active and update_config.
const ACTIVE_CONFIG = '/agentcc/org-configs/active/';
const UPDATE_CONFIG = '/agentcc/gateways/default/update-config/';
const UI_READY = 60_000;

type Audit = { enabled: boolean; min_severity: string; categories: string[]; sinks: { type: string; path: string }[] };
type Active = { result: { version: number; audit: Audit } | null };

test('GW-E2E-072: A gateway admin sees that stored audit settings are not used yet and cannot edit them', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-072',
    area: 'gateway',
    userGoal: 'A gateway admin is told that the organization audit settings have no effect yet, and keeps the ones already stored',
    steps: [
      'store audit settings through the config API, as an earlier console save did',
      'open Gateway settings, Org config, and the Audit tab of the editor',
      'save another section of the config through the config API',
    ],
    backendChecks: [
      'a save of another section succeeds as a new version and keeps the audit settings unchanged',
    ],
    browserChecks: [
      'the tab says the gateway does not use these settings yet, and shows the stored values in a read-only field with no switch',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);
  const name = `e2e-audit-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // contracts/gateway_admin.py AuditOrgConfig.
  const audit: Audit = {
    enabled: true,
    min_severity: 'warn',
    categories: ['auth'],
    sinks: [{ type: 'file', path: `/tmp/${name}.log` }],
  };
  const active = async () => (await actor.api.get<Active>(ACTIVE_CONFIG)).result;
  const earlier = (await active())?.audit;
  await actor.api.post(UPDATE_CONFIG, { audit });
  try {
    const stored = (await active())!;
    expect(stored.audit).toEqual(audit);
    await testInfo.attach('stored-config', {
      body: JSON.stringify({ organization: actor.organizationId, version: stored.version, name }),
      contentType: 'application/json',
    });

    await page.goto(ORG_CONFIG_ROUTE);
    await page.getByRole('button', { name: 'Edit config', exact: true }).click({ timeout: UI_READY });
    const editor = page.getByRole('dialog', { name: 'Edit organization config' });
    await editor.getByRole('tab', { name: 'Audit', exact: true }).click({ timeout: UI_READY });
    await expect(editor.getByText(
      'The gateway does not use these settings yet, so you can view them here but not change them.',
      { exact: true },
    )).toBeVisible({ timeout: UI_READY });
    const values = editor.getByLabel('Stored audit settings');
    await expect(values).toHaveJSProperty('readOnly', true);
    expect(JSON.parse(await values.inputValue())).toEqual(audit);
    await expect(editor.getByRole('checkbox')).toHaveCount(0);

    await actor.api.post(UPDATE_CONFIG, { model_map: { [name]: 'gpt-4o-mini' } });
    const after = (await active())!;
    expect(after.version).toBeGreaterThan(stored.version);
    expect(after.audit).toEqual(audit);
  } finally {
    // update-config merges a section, so null removes what the flow added.
    await actor.api.post(UPDATE_CONFIG, {
      audit: { enabled: null, min_severity: null, categories: null, sinks: null, ...earlier },
    });
  }
});
