import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { authInitScript } from '../../lib/auth';
import { provisionActor } from '../../lib/provisioning';

// GuardrailManagementSection.jsx TAB_SLUGS: Rules tab ("rules") and Configuration tab ("configuration").
const RULES_ROUTE = '/dashboard/gateway/guardrails/rules';
const CONFIG_ROUTE = '/dashboard/gateway/guardrails/configuration';
// agentcc/urls.py: AgentccGuardrailPolicyViewSet, AgentccOrgConfigViewSet, and update-guardrail.
const POLICIES = '/agentcc/guardrail-policies/';
const CONFIGS = '/agentcc/org-configs/';
const UPDATE_GUARDRAIL_PATH = '/update-guardrail/';
// AgentccGatewayViewSet.update_config, where the Configuration tab saves.
const UPDATE_CONFIG_PATH = '/update-config/';
const UI_READY = 60_000;
const PARTNER_RULE = 'lakera-guard';
const PARTNER_LABEL = 'Lakera Guard';
const POLICY_CHECK = 'pii-detection';
const INITIAL_THRESHOLD = 0.7;
const EDITED_THRESHOLD = 0.8;
const SYNTHETIC_SECRET = 'sk-e2e-lakera-partner-secret';

type GuardrailEntry = {
  name: string;
  stage?: string;
  mode?: string;
  action?: string;
  threshold?: number;
  confidence_threshold?: number;
  enabled?: boolean;
  config?: Record<string, unknown>;
  _policy?: string;
  _policy_name?: string;
  _mode?: string;
  _scope?: string;
};

type GuardrailsSection = {
  fail_open?: boolean;
  pipeline_mode?: string;
  timeout_ms?: number;
  checks?: GuardrailEntry[];
  rules?: GuardrailEntry[];
};

type OrgConfigResult = { id: string; version: number; guardrails: GuardrailsSection };
type Envelope<T> = { result: T };
type PolicyResult = { id: string; name: string };
type StoredOrgConfigRow = { id: string; version: number; guardrails: GuardrailsSection };
type StoredPolicyRow = { id: string; name: string; encrypted_check_configs: string | null };

async function seedPolicyChecksWithPartnerRule(
  api: Awaited<ReturnType<typeof provisionActor>>['api'],
  suffix: string,
) {
  const policy = await api.post<Envelope<PolicyResult>>(POLICIES, {
    name: `e2e-policy-checks-${suffix}`,
    description: 'Policy-synced checks list for partner rule coexistence test',
    scope: 'global',
    mode: 'enforce',
    is_active: true,
    priority: 100,
    checks: [
      {
        name: POLICY_CHECK,
        enabled: true,
        action: 'block',
        threshold: 0.8,
        config: {},
      },
    ],
  });

  const synced = await api.get<Envelope<OrgConfigResult>>(`${CONFIGS}active/`);
  const syncedChecks = synced.result.guardrails.checks;
  expect(Array.isArray(syncedChecks)).toBe(true);
  expect(syncedChecks?.some((entry) => entry.name === POLICY_CHECK && entry._policy === policy.result.id)).toBe(true);

  const seeded = await api.post<Envelope<OrgConfigResult>>(CONFIGS, {
    guardrails: {
      pipeline_mode: 'parallel',
      timeout_ms: 1000,
      fail_open: false,
      checks: syncedChecks,
      rules: [
        {
          name: PARTNER_RULE,
          stage: 'pre',
          mode: 'sync',
          action: 'block',
          threshold: INITIAL_THRESHOLD,
          enabled: true,
          config: { provider: 'lakera', api_key: SYNTHETIC_SECRET },
        },
      ],
    },
    change_description: `seed partner rule beside policy checks ${suffix}`,
  });

  return { policyId: policy.result.id, config: seeded.result };
}

test('GW-E2E-031: editing a guardrail rule beside a policy checks list preserves _policy, stage, credentials and checks', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-031',
    area: 'gateway',
    userGoal: 'An org admin edits a partner guardrail rule threshold in the Rules drawer and saves another Guardrails setting in Org Config without losing the rule policy link, stage, encrypted credentials, or policy-synced checks list',
    steps: [
      'seed an organization with a global policy-synced checks list and a credentialed partner rule beside it',
      'open Guardrails Rules, open the partner rule drawer, raise its match threshold and save',
      'verify in storage and active org config that the rule keeps _policy, stage and encrypted credentials and the policy checks list is unchanged',
      'open Guardrails Configuration, toggle Fail Open, Save and activate and reload',
      'verify in storage and active org config that Fail Open persisted while the rule keeps its edited threshold, _policy, stage and encrypted credentials and the policy checks list is unchanged',
    ],
    backendChecks: [
      'PG agentcc_org_config stores the updated partner rule threshold with its original _policy UUID, stage="pre", encrypted api_key sentinel, and unchanged policy-synced checks list after both saves',
      'PG agentcc_guardrail_policy retains non-empty encrypted_check_configs on the rule owning policy across both saves',
      'active org-config API returns the same preserved _policy, stage, masked credential sentinel, and checks list without leaking plaintext secret',
    ],
  }),
}, async ({ browser, probe }, testInfo) => {
  test.setTimeout(360_000);
  const accounts = await request.newContext({ baseURL: E2E.apiUrl });
  const actor = await provisionActor(accounts, `gw-rule-policy-${testInfo.workerIndex}`);
  const context = await browser.newContext({ baseURL: E2E.appUrl });
  await context.addInitScript(authInitScript, {
    access: actor.tokens.access,
    refresh: actor.tokens.refresh,
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  const page = await context.newPage();
  const blockedURLs: string[] = [];
  await context.route('**/*', (route) => {
    const host = new URL(route.request().url()).hostname;
    if (['localhost', '127.0.0.1', 'backend', 'frontend', 'mock-llm', 'agentcc-gateway'].includes(host)) {
      return route.continue();
    }
    blockedURLs.push(route.request().url());
    return route.abort();
  });

  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const { policyId, config: seededConfig } = await seedPolicyChecksWithPartnerRule(actor.api, suffix);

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

  const initialStored = await readActiveOrgConfig();
  const initialPartner = initialStored.guardrails.rules?.find((r) => r.name === PARTNER_RULE);
  expect(initialPartner).toBeDefined();
  const ownerPolicyId = initialPartner?._policy;
  expect(ownerPolicyId).toBeTruthy();
  expect(initialPartner?.stage).toBe('pre');
  expect(initialPartner?.config?.api_key).toBeTruthy();
  expect(initialPartner?.config?.api_key).not.toBe(SYNTHETIC_SECRET);
  const initialChecks = initialStored.guardrails.checks;
  expect(Array.isArray(initialChecks)).toBe(true);
  expect(initialChecks?.some((c) => c.name === POLICY_CHECK && c._policy === policyId)).toBe(true);

  const readOwnerPolicy = async () => {
    const rows = await probe.pg<StoredPolicyRow>(
      `SELECT id, name, encrypted_check_configs
         FROM agentcc_guardrail_policy
        WHERE organization_id = $1 AND id = $2 AND NOT deleted`,
      [actor.organizationId, ownerPolicyId],
    );
    expect(rows).toHaveLength(1);
    return rows[0];
  };
  const initialOwnerPolicy = await readOwnerPolicy();
  expect(initialOwnerPolicy.encrypted_check_configs).toBeTruthy();

  await testInfo.attach('seeded-guardrails', {
    body: JSON.stringify({
      organizationId: actor.organizationId,
      policyId,
      ownerPolicyId,
      version: seededConfig.version,
      initialPartner,
      initialChecks,
    }),
    contentType: 'application/json',
  });

  const assertPreservedState = async (expectedThreshold: number, expectedFailOpen: boolean) => {
    const stored = await readActiveOrgConfig();
    const partner = stored.guardrails.rules?.find((r) => r.name === PARTNER_RULE);
    expect(partner).toBeDefined();
    expect(partner?.threshold).toBeCloseTo(expectedThreshold, 5);
    expect(partner?._policy).toBe(ownerPolicyId);
    expect(partner?.stage).toBe('pre');
    expect(partner?.config?.provider).toBe('lakera');
    expect(partner?.config?.api_key).toBeTruthy();
    expect(partner?.config?.api_key).not.toBe(SYNTHETIC_SECRET);
    expect(stored.guardrails.checks).toEqual(initialChecks);
    expect(Boolean(stored.guardrails.fail_open)).toBe(expectedFailOpen);

    const ownerPolicy = await readOwnerPolicy();
    expect(ownerPolicy.encrypted_check_configs).toBeTruthy();

    const active = await actor.api.get<Envelope<OrgConfigResult>>(`${CONFIGS}active/`);
    const apiPartner = active.result.guardrails.rules?.find((r) => r.name === PARTNER_RULE);
    expect(apiPartner?._policy).toBe(ownerPolicyId);
    expect(apiPartner?.stage).toBe('pre');
    expect(apiPartner?.threshold).toBeCloseTo(expectedThreshold, 5);
    expect(apiPartner?.config?.api_key).toBeTruthy();
    expect(apiPartner?.config?.api_key).not.toBe(SYNTHETIC_SECRET);
    expect(active.result.guardrails.checks).toEqual(initialChecks);
    expect(Boolean(active.result.guardrails.fail_open)).toBe(expectedFailOpen);
  };

  try {
    await test.step('UI: edit partner rule threshold in Rules drawer', async () => {
      await page.goto(RULES_ROUTE, { waitUntil: 'domcontentloaded' });
      const ruleCell = page.getByText(PARTNER_LABEL, { exact: true }).first();
      await expect(ruleCell).toBeVisible({ timeout: UI_READY });
      await ruleCell.click();

      const drawer = page.getByRole('dialog', { name: PARTNER_LABEL });
      await expect(drawer).toBeVisible({ timeout: UI_READY });
      const slider = drawer.getByRole('slider', { name: /Match threshold/ });
      await expect(slider).toBeVisible({ timeout: UI_READY });
      await slider.focus();
      await page.keyboard.press('ArrowRight');
      await page.keyboard.press('ArrowRight');
      await expect(drawer.getByText(/Match threshold:\s*0\.80/)).toBeVisible({ timeout: UI_READY });

      const updated = page.waitForResponse(
        (res) => res.url().includes(UPDATE_GUARDRAIL_PATH) && res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await drawer.getByRole('button', { name: 'Save', exact: true }).click();
      expect((await updated).status()).toBe(200);
      await expect(drawer).toBeHidden({ timeout: UI_READY });
    });

    await test.step('storage: rule edit preserves _policy, stage, credentials and checks list', async () => {
      await assertPreservedState(EDITED_THRESHOLD, false);
    });

    await test.step('UI: save Fail Open in Org Config Guardrails', async () => {
      await page.goto(CONFIG_ROUTE, { waitUntil: 'domcontentloaded' });
      const toggle = page.getByRole('checkbox', { name: 'Fail Open' });
      await expect(toggle).not.toBeChecked({ timeout: UI_READY });
      await toggle.check();

      const saved = page.waitForResponse(
        (res) => res.url().includes(UPDATE_CONFIG_PATH) && res.request().method() === 'POST',
        { timeout: UI_READY },
      );
      await page.getByRole('button', { name: 'Save and activate', exact: true }).click();
      expect((await saved).status()).toBe(200);

      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.getByRole('checkbox', { name: 'Fail Open' })).toBeChecked({ timeout: UI_READY });
    });

    await test.step('storage: Org Config save preserves rule threshold, _policy, stage, credentials and checks list', async () => {
      await assertPreservedState(EDITED_THRESHOLD, true);
    });

    expect(blockedURLs).toEqual([]);
  } finally {
    await context.close();
    await accounts.dispose();
  }
});
