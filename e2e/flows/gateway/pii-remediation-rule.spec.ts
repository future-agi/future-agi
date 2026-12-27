import type { Page, Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py: AgentccOrgConfigViewSet and the gateway config and update-guardrail actions.
const CONFIGS = '/agentcc/org-configs/';
const GATEWAYS = '/agentcc/gateways/';
const UPDATE_GUARDRAIL_PATH = '/update-guardrail/';
const UI_READY = 60_000;
// guardrails/catalog/builtin-checks.js BUILT_IN_CHECKS: the PII check's name and label.
const PII_CHECK = 'pii-detection';
const PII_LABEL = /^PII detection$/i;
// settings/guardrailChecks.js PII_REMEDIATION_FIELD and PII_REMEDIATION_OPTIONS.
const REMEDIATION_FIELD = /^PII Remediation/;
const REDACT_LABEL = 'Redact (replace with [REDACTED:<type>])';
const NONE_LABEL = 'None (detect only)';
const SEEDED_ENTITIES = ['EMAIL'];
// e2e/stack/gateway.e2e.yaml guardrails: enabled true, fail_open true; server.go configHandler
// reports them as guardrail_pipeline.
const STACK_PIPELINE = { enabled: true, fail_open: true };

type GuardrailEntry = {
  name?: string;
  enabled?: boolean;
  action?: string;
  config?: Record<string, unknown>;
};
type GuardrailsSection = {
  checks?: GuardrailEntry[] | Record<string, GuardrailEntry>;
  rules?: GuardrailEntry[];
};
type Envelope<T> = { result: T };
type OrgConfigResult = { id: string; version: number; guardrails: GuardrailsSection };
type GatewayItem = { id: string };
type GatewayConfigResult = {
  guardrail_pipeline?: { enabled?: boolean; fail_open?: boolean; mode?: string };
};
type StoredOrgConfigRow = { id: string; version: number; guardrails: GuardrailsSection };
type UpdateGuardrailBody = { name?: string; config?: { config?: Record<string, unknown> } };

function piiEntry(guardrails: GuardrailsSection): GuardrailEntry | undefined {
  const fromRules = guardrails.rules?.find((entry) => entry.name === PII_CHECK);
  if (fromRules) return fromRules;
  const checks = guardrails.checks;
  if (Array.isArray(checks)) return checks.find((entry) => entry.name === PII_CHECK);
  return checks?.[PII_CHECK];
}

async function openRulesView(page: Page): Promise<void> {
  await page.getByTestId('omega-product-switcher').click({ timeout: UI_READY });
  await page.getByRole('menuitem', { name: /AI Gateway/i }).click({ timeout: UI_READY });
  await page.getByRole('link', { name: 'Guardrails', exact: true }).click({ timeout: UI_READY });
  await page.getByRole('tab', { name: 'Rules', exact: true }).click({ timeout: UI_READY });
  await expect(page).toHaveURL(/\/dashboard\/gateway\/guardrails(?:\/rules)?\/?$/, { timeout: UI_READY });
}

test('GW-E2E-057: the gateway reports guardrails on and the PII rule saves Redact, then None removes remediation', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-057',
    area: 'gateway',
    userGoal: 'An org admin sees whether the gateway runs guardrails, picks a PII remediation in the Rules drawer by its label, and turning it back to None leaves no remediation stored',
    steps: [
      'seed an active org config with a PII detection rule that has entity types and no remediation',
      'read the gateway config API and confirm it reports the stack gateway guardrail pipeline as on',
      'sign in, open AI Gateway, Guardrails, Rules and confirm no guardrails-off banner shows beside the PII rule',
      'open the PII rule drawer, pick Redact by its label and save',
      'verify the saved request, storage and active org config hold remediation redact, then reopen the drawer and see the Redact label',
      'pick None and save, then verify the request, storage and active org config hold no remediation key and the entity types stay',
    ],
    backendChecks: [
      'GET /agentcc/gateways/{id}/config/ returns guardrail_pipeline.enabled true and fail_open true for the e2e gateway',
      'PG agentcc_org_config active row stores the PII rule config.remediation "redact" after the Redact save',
      'PG agentcc_org_config active row stores the PII rule config with no remediation key and entities ["EMAIL"] after the None save',
      'active org-config API returns the same PII rule config as storage after each save',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(10 * UI_READY + 60_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;

  const seeded = await actor.api.post<Envelope<OrgConfigResult>>(CONFIGS, {
    guardrails: {
      pipeline_mode: 'parallel',
      timeout_ms: 1000,
      fail_open: false,
      rules: [
        {
          name: PII_CHECK,
          stage: 'pre',
          mode: 'sync',
          action: 'warn',
          threshold: 0.8,
          enabled: true,
          config: { entities: SEEDED_ENTITIES },
        },
      ],
    },
    change_description: `seed PII rule without remediation ${suffix}`,
  });

  const readActiveOrgConfig = async () => {
    const rows = await probe.pg<StoredOrgConfigRow>(
      `SELECT id, version, guardrails
         FROM agentcc_org_config
        WHERE organization_id = $1 AND is_active = true AND NOT deleted
        ORDER BY version DESC
        LIMIT 1`,
      [actor.organizationId],
    );
    expect(rows).toHaveLength(1);
    return rows[0];
  };

  const assertStoredPiiConfig = async (expected: Record<string, unknown>) => {
    const stored = await readActiveOrgConfig();
    expect(piiEntry(stored.guardrails)?.config).toEqual(expected);
    const active = await actor.api.get<Envelope<OrgConfigResult>>(`${CONFIGS}active/`);
    expect(piiEntry(active.result.guardrails)?.config).toEqual(expected);
    return stored;
  };

  const seededStored = await assertStoredPiiConfig({ entities: SEEDED_ENTITIES });

  const gateways = await actor.api.get<Envelope<GatewayItem[]>>(GATEWAYS);
  expect(gateways.result.length).toBeGreaterThan(0);
  const gatewayId = gateways.result[0].id;

  await testInfo.attach('seeded-guardrails', {
    body: JSON.stringify({
      organizationId: actor.organizationId,
      gatewayId,
      seededVersion: seeded.result.version,
      storedId: seededStored.id,
      storedVersion: seededStored.version,
      guardrails: seededStored.guardrails,
    }),
    contentType: 'application/json',
  });

  await test.step('API: the gateway config reports the guardrail pipeline on', async () => {
    const config = await actor.api.get<Envelope<GatewayConfigResult>>(`${GATEWAYS}${gatewayId}/config/`);
    expect(config.result.guardrail_pipeline).toMatchObject(STACK_PIPELINE);
    expect(typeof config.result.guardrail_pipeline?.mode).toBe('string');
  });

  await signInThroughPage(page, actor, { timeout: UI_READY });

  const drawer = page.getByRole('dialog', { name: PII_LABEL });
  const remediation = drawer.getByRole('combobox', { name: REMEDIATION_FIELD });

  const openPiiDrawer = async () => {
    const ruleCell = page.getByText(PII_LABEL).first();
    await expect(ruleCell).toBeVisible({ timeout: UI_READY });
    await ruleCell.click();
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(remediation).toBeVisible({ timeout: UI_READY });
  };

  const saveAndReadBody = async () => {
    const updated = page.waitForResponse(
      (res) => res.url().includes(UPDATE_GUARDRAIL_PATH) && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await drawer.getByRole('button', { name: 'Save', exact: true }).click();
    const response = await updated;
    expect(response.status()).toBe(200);
    await expect(drawer).toBeHidden({ timeout: UI_READY });
    const sent: Request = response.request();
    return sent.postDataJSON() as UpdateGuardrailBody;
  };

  await test.step('UI: Rules shows the PII rule and no guardrails-off banner', async () => {
    const configRead = page.waitForResponse(
      (res) => new URL(res.url()).pathname.endsWith(`${GATEWAYS}${gatewayId}/config/`) && res.request().method() === 'GET',
      { timeout: UI_READY },
    );
    await openRulesView(page);
    const shown = (await (await configRead).json()) as Envelope<GatewayConfigResult>;
    expect(shown.result.guardrail_pipeline?.enabled).toBe(true);
    await expect(page.getByText(PII_LABEL).first()).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('guardrails-off-banner')).toHaveCount(0);
  });

  await test.step('UI: pick Redact by its label and save', async () => {
    await openPiiDrawer();
    await expect(remediation).toHaveText(NONE_LABEL, { timeout: UI_READY });
    await remediation.click();
    await page.getByRole('option', { name: REDACT_LABEL, exact: true }).click();
    await expect(remediation).toHaveText(REDACT_LABEL, { timeout: UI_READY });
    const body = await saveAndReadBody();
    expect(body.config?.config?.remediation).toBe('redact');
  });

  await test.step('storage: the PII rule stores remediation redact', async () => {
    await assertStoredPiiConfig({ entities: SEEDED_ENTITIES, remediation: 'redact' });
  });

  await test.step('UI: reopen shows Redact by its label, pick None and save', async () => {
    await openPiiDrawer();
    await expect(remediation).toHaveText(REDACT_LABEL, { timeout: UI_READY });
    await remediation.click();
    await page.getByRole('option', { name: NONE_LABEL, exact: true }).click();
    await expect(remediation).toHaveText(NONE_LABEL, { timeout: UI_READY });
    const body = await saveAndReadBody();
    expect(body.config?.config).toBeDefined();
    expect(Object.keys(body.config?.config ?? {})).not.toContain('remediation');
  });

  await test.step('storage: the PII rule stores no remediation key and keeps its entity types', async () => {
    const stored = await assertStoredPiiConfig({ entities: SEEDED_ENTITIES });
    expect(Object.keys(piiEntry(stored.guardrails)?.config ?? {})).not.toContain('remediation');
  });
});
