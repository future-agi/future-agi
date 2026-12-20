import { request } from '@playwright/test';
import { test as freshActorTest, expect } from '../../lib/fresh-actor';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';

// The organization audit-log reader is Enterprise-gated (accounts/views/audit_log_views.py,
// check_ee_feature(AUDIT_LOGS)). A fresh e2e-licensed-* organization has it
// (e2e/stack/backend E2E_LICENSED_FEATURES, as SET-E2E-013 uses); the rest of lib/fresh-actor
// (session, probe) follows this actor by name.
const LICENSED_EMAIL_PREFIX = 'e2e-licensed-';
const test = freshActorTest.extend({
  actor: async ({}, use, testInfo) => {
    const req = await request.newContext({ baseURL: E2E.apiUrl });
    try {
      const actor = await provisionActor(req, `licensed-fresh-${testInfo.workerIndex}-${Date.now().toString(36)}`);
      if (!actor.email.startsWith(LICENSED_EMAIL_PREFIX)) {
        throw new Error(`SET-E2E-015: ${actor.email} lacks ${LICENSED_EMAIL_PREFIX}`);
      }
      await testInfo.attach('fresh-actor', { contentType: 'application/json', body: JSON.stringify({
        email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
      await use(actor);
    } finally { await req.dispose(); }
  },
});

const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

const GATEWAY_KEYS_PAGE = '/dashboard/gateway/keys';
const ORG_AUDIT_ROUTE = '/dashboard/settings/audit-log';
const ORG_AUDIT_API = '/accounts/organization/audit-logs/';
const GATEWAY_KEYS_API = '/agentcc/api-keys/';
const ORG_KEYS_CREATE_API = '/accounts/key/generate_secret_key/';
const GATEWAY_KEYS_AUDIT_HREF = `${ORG_AUDIT_ROUTE}?tab=organization&category=gateway_keys`;

interface CreatedGatewayKey {
  id: string;
  name: string;
  key_prefix: string;
  gateway_key_id: string;
}

interface CreatedOrgKey {
  key_id: string;
  key_name: string;
}

interface OrgAuditEntry {
  id: string;
  action: string;
  scope: string;
  target_id: string;
  changes: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

interface OrgAuditListEnvelope {
  status: boolean;
  result: {
    results: OrgAuditEntry[];
    total: number;
    limit: number;
    offset: number;
  };
}

test('SET-E2E-015: org admin views gateway key audit history via deep link, filters categories, and opens workspace audit tabs', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-015',
    area: 'settings',
    userGoal: 'An organization owner creates keys, follows the View key audit history link on Gateway API keys to the Organization audit log pre-filtered to gateway keys, switches audit categories, and accesses the Organization tab from Workspace audit log.',
    steps: [
      'seed an organization API key and a gateway API key so both audit actions exist for the organization',
      'open /dashboard/gateway/keys and click View key audit history',
      'land on /dashboard/settings/audit-log?tab=organization&category=gateway_keys with Gateway API keys pre-selected',
      'expand the Created gateway API key row to read the key name and metadata details',
      'switch the audit category filter to API keys and All events to confirm category filtering',
      'open /dashboard/settings/workspace/:workspaceId/audit-log and confirm the Organization audit log loads directly when the workspace audit route is absent (or via the Organization tab when configured)',
    ],
    backendChecks: [
      'accounts_audit_log persists gateway_api_key.created and api_key.created rows scoped to the organization',
      'GET /accounts/organization/audit-logs/ returns both events for the organization owner and rejects unauthenticated callers with 401',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(240_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const gatewayKeyName = `e2e-gw-audit-${suffix}`;
  const orgKeyName = `e2e-org-audit-${suffix}`;

  const [orgKeyResp, gwKeyResp] = await Promise.all([
    actor.api.post<{ status: boolean; result: CreatedOrgKey }>(ORG_KEYS_CREATE_API, {
      key_name: orgKeyName,
    }),
    actor.api.post<{ status: boolean; result: CreatedGatewayKey }>(GATEWAY_KEYS_API, {
      name: gatewayKeyName,
    }),
  ]);
  const orgKey = orgKeyResp.result;
  const gwKey = gwKeyResp.result;

  await testInfo.attach('seeded-audit-keys', {
    contentType: 'application/json',
    body: JSON.stringify({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      gatewayKeyId: gwKey.id,
      gatewayKeyName,
      orgKeyId: orgKey.key_id,
      orgKeyName,
    }),
  });

  await test.step('backend: verify persisted audit rows and reader auth', async () => {
    const pgRows = await probe.pg<{
      action: string;
      scope: string;
      target_id: string;
    }>(
      `SELECT action, scope, target_id FROM accounts_audit_log
       WHERE organization_id = $1 AND target_id = ANY($2::uuid[])
       ORDER BY created_at DESC`,
      [actor.organizationId, [gwKey.id, orgKey.key_id]],
    );
    expect(pgRows.map((row) => row.action).sort()).toEqual([
      'api_key.created',
      'gateway_api_key.created',
    ]);

    const auditResp = await actor.api.get<OrgAuditListEnvelope>(ORG_AUDIT_API, {
      limit: 50,
      offset: 0,
    });
    const actions = auditResp.result.results.map((entry) => entry.action);
    expect(actions).toContain('gateway_api_key.created');
    expect(actions).toContain('api_key.created');

    const unauth = await fetch(`${E2E.apiUrl}${ORG_AUDIT_API}`, {
      headers: { Connection: 'close' },
    });
    expect(unauth.status).toBe(401);
  });

  await test.step('UI: follow View key audit history from Gateway API keys', async () => {
    await page.goto(GATEWAY_KEYS_PAGE, { waitUntil: 'domcontentloaded' });
    const historyLink = page.getByTestId('gateway-keys-audit-history-link');
    await ui(historyLink).toBeVisible();
    await ui(historyLink).toHaveAttribute('href', GATEWAY_KEYS_AUDIT_HREF);
    await historyLink.click();

    await ui(page).toHaveURL(
      /\/dashboard\/settings\/audit-log\?tab=organization&category=gateway_keys/,
    );
    await ui(page.getByTestId('organization-audit-log-panel')).toBeVisible();
    await ui(page.getByTestId('org-audit-category-select').locator('input')).toHaveValue('gateway_keys');

    const list = page.getByTestId('org-audit-list');
    await ui(list.getByText('Created gateway API key').first()).toBeVisible();
    await expect(list.getByText('Created API key')).toHaveCount(0);

    const gatewayEntry = page
      .getByTestId('org-audit-entry')
      .filter({ hasText: 'gateway_api_key.created' })
      .first();
    await gatewayEntry.getByRole('button').click();
    await ui(gatewayEntry.getByTestId('org-audit-entry-details')).toContainText(
      gatewayKeyName,
    );
  });

  await test.step('UI: switch audit categories on Organization audit log', async () => {
    await page.getByRole('combobox', { name: 'Audit category' }).click();
    await page.getByRole('option', { name: 'API keys', exact: true }).click();

    const list = page.getByTestId('org-audit-list');
    await ui(list.getByText('Created API key').first()).toBeVisible();
    await expect(list.getByText('Created gateway API key')).toHaveCount(0);

    await page.getByRole('combobox', { name: 'Audit category' }).click();
    await page.getByRole('option', { name: 'All events', exact: true }).click();
    await ui(list.getByText('Created gateway API key').first()).toBeVisible();
    await ui(list.getByText('Created API key').first()).toBeVisible();
  });

  await test.step('UI: open workspace audit log route as org admin', async () => {
    await page.goto(`/dashboard/settings/workspace/${actor.workspaceId}/audit-log`, {
      waitUntil: 'domcontentloaded',
    });
    await ui(page.getByTestId('workspace-audit-log')).toBeVisible();
    const orgTab = page.getByTestId('audit-tab-organization');
    if (await orgTab.isVisible()) {
      await ui(page.getByTestId('audit-tab-workspace')).toBeVisible();
      await orgTab.click();
      await ui(page).toHaveURL(/tab=organization/);
    } else {
      await expect(page.getByTestId('audit-tab-workspace')).toHaveCount(0);
    }

    await ui(page.getByTestId('organization-audit-log-panel')).toBeVisible();
    await ui(
      page.getByTestId('org-audit-list').getByText('Created gateway API key').first(),
    ).toBeVisible();
  });
});
