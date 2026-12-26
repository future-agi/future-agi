import type { APIResponse } from '@playwright/test';
// A brand-new organization for this test alone (lib/fresh-actor): the flow asserts its exact plan and
// credit balance, which a worker-shared organization cannot guarantee.
import { test, expect } from '../../lib/fresh-actor';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedCreditGrant, seedLedgerCredential } from '../../lib/ledger-seed';

// Browserless: the hosted sandbox service asks Future AGI, with its billing-ledger service credential,
// whether an organization may start sandboxes; no page shows this answer.
//
// ee/usage/urls.py (v2-sandbox-entitlement, mounted at usage/ by tfc/urls.py) and
// ee/usage/views/sandbox_entitlement.py SandboxEntitlementView / resolve_sandbox_entitlement_payload.
const ENTITLEMENT = '/usage/v2/sandbox-entitlement/';
// ee/usage/services/usage_ingest.py TOKEN_PREFIX.
const TOKEN_PREFIX = 'fa_ledger_';
// A promotional grant, in micro-dollars (ee/usage/services/managed_credits.py grant); 1234 cents.
const GRANT_MICROS = 12_340_000;
const GRANT_CENTS = 1234;

async function read(response: APIResponse) {
  return { status: response.status(), body: await response.json().catch(() => null) };
}

test('SET-E2E-011: the hosted sandbox service reads an organization\'s plan and credit balance with its ledger credential', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-011', area: 'settings',
    userGoal: 'The hosted sandbox service, holding a billing-ledger credential bound to an organization, learns whether that organization may start sandboxes from its plan and credit balance, and learns nothing about organizations the credential is not bound to.',
    steps: [
      'mint a ledger service credential bound to the actor organization',
      'ask for the organization\'s sandbox entitlement before it has credit',
      'grant the organization promotional credit',
      'ask again',
      'ask for an organization the credential is not bound to, with no org id, with no credential and with an unknown credential',
    ],
    backendChecks: [
      'The credential and its binding to the actor organization are stored in Postgres usage_ledgerservicecredential and usage_ledgercredentialbinding.',
      'A Free organization without credit is answered depleted for insufficient credits with a zero balance and the Free plan\'s single sandbox.',
      'After the grant the managed credit account in Postgres holds the granted amount and the entitlement answers allowed with that balance in cents.',
      'An unbound organization is refused with org_not_permitted, a missing org id with invalid_request, and a missing or unknown credential with unauthenticated.',
    ],
  }),
}, async ({ actor, probe, request }, testInfo) => {
  const seeded = seedLedgerCredential(actor.organizationId);
  expect(seeded.token.startsWith(TOKEN_PREFIX)).toBe(true);
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    organizationId: actor.organizationId, credentialId: seeded.credential_id }) });

  const ask = (params: Record<string, string>, headers: Record<string, string> = { Authorization: `Bearer ${seeded.token}` }) =>
    request.get(`${E2E.apiUrl}${ENTITLEMENT}`, { params, headers, failOnStatusCode: false });

  await test.step('the credential is bound to the organization', async () => {
    const bindings = await probe.pg<{ organization_id: string; workspace_id: string | null; enabled: boolean }>(
      `SELECT b.organization_id::text AS organization_id, b.workspace_id::text AS workspace_id, c.enabled
         FROM usage_ledgercredentialbinding b JOIN usage_ledgerservicecredential c ON c.id = b.credential_id
        WHERE c.id::text = $1`, [seeded.credential_id]);
    expect(bindings).toEqual([{ organization_id: actor.organizationId, workspace_id: null, enabled: true }]);
  });

  await test.step('a Free organization without credit is depleted', async () => {
    expect(await read(await ask({ org_id: actor.organizationId }))).toEqual({ status: 200, body: {
      status: 'depleted', allowed: false, can_run_sandboxes: false, has_paid_plan: false,
      org_id: actor.organizationId, plan_id: 'free', plan_name: 'Free', balance_cents: 0,
      sandbox_concurrency_limit: 1, reason: 'insufficient_credits',
    } });
  });

  await test.step('granted credit admits it', async () => {
    const grant = seedCreditGrant(actor.organizationId, GRANT_MICROS);
    expect(grant.created).toBe(true);
    const accounts = await probe.pg<{ granted: string; spent: string }>(
      `SELECT granted_total_micros::text AS granted, settled_spend_micros::text AS spent
         FROM usage_managedcreditaccount WHERE organization_id::text = $1`, [actor.organizationId]);
    expect(accounts).toEqual([{ granted: String(GRANT_MICROS), spent: '0' }]);
    expect(await read(await ask({ org_id: actor.organizationId }))).toEqual({ status: 200, body: {
      status: 'allowed', allowed: true, can_run_sandboxes: true, has_paid_plan: false,
      org_id: actor.organizationId, plan_id: 'free', plan_name: 'Free', balance_cents: GRANT_CENTS,
      sandbox_concurrency_limit: 1,
    } });
  });

  await test.step('nothing is answered outside the credential\'s binding', async () => {
    const unbound = await read(await ask({ org_id: '00000000-0000-4000-8000-000000000000' }));
    expect(unbound.status).toBe(403);
    expect(JSON.stringify(unbound.body)).toContain('org_not_permitted');
    const noOrg = await read(await ask({}));
    expect(noOrg.status).toBe(400);
    expect(JSON.stringify(noOrg.body)).toContain('invalid_request');
    const anonymous = await read(await ask({ org_id: actor.organizationId }, {}));
    expect(anonymous.status).toBe(401);
    expect(JSON.stringify(anonymous.body)).toContain('unauthenticated');
    const unknown = await read(await ask({ org_id: actor.organizationId },
      { Authorization: `Bearer ${TOKEN_PREFIX}not-a-minted-credential` }));
    expect(unknown.status).toBe(401);
    expect(JSON.stringify(unknown.body)).toContain('unauthenticated');
  });
});
