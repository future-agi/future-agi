import { request as pwRequest, type APIRequestContext } from '@playwright/test';
import { test as base, expect } from './fixtures';
import { E2E } from './env';
import { provisionActor } from './provisioning';
import { ScopeActors, provideScopeActors, scopePrefix, test as scopeBase } from './scope-actors';

// The licensed customer: an org whose member signed up as
// e2e-licensed-…@futureagi.com. The test image allows Instant eval, Insights,
// Error Feed, Epoch and SAML SSO for such an org only (E2E_LICENSED_EMAIL_PREFIX
// in e2e/stack/backend/settings_e2e.py); every other org keeps the stack's
// unlicensed answer, which OBS-E2E-053, OBS-E2E-058 and SET-E2E-009 pin.
export const LICENSED_EMAIL_PREFIX = 'e2e-licensed-';

export const test = base.extend({
  // Overrides only the worker-scoped actor. context, page and probe take
  // `actor` by name, so they follow it. A different worker-fixture set gets
  // its own workers, so this actor never serves an ordinary spec.
  actor: [async ({}, use, workerInfo) => {
    const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
    const actor = await provisionActor(req, `licensed-w${workerInfo.workerIndex}`);
    if (!actor.email.startsWith(LICENSED_EMAIL_PREFIX)) {
      throw new Error(`licensed customer: ${actor.email} lacks ${LICENSED_EMAIL_PREFIX}`);
    }
    await use(actor);
    await req.dispose();
  }, { scope: 'worker' }],
});

/** Signs a scope-actors owner up as a licensed customer, so its whole organization is licensed. */
async function licensedOwner(req: APIRequestContext, label: string) {
  const owner = await provisionActor(req, `licensed-${label}`);
  if (!owner.email.startsWith(LICENSED_EMAIL_PREFIX)) {
    throw new Error(`licensed scope owner: ${owner.email} lacks ${LICENSED_EMAIL_PREFIX}`);
  }
  return owner;
}

// lib/scope-actors.ts's test with both owners licensed customers. Members it invites join
// owner A's organization, so they are licensed through it.
export const licensedScopeTest = scopeBase.extend<{ scopeActors: ScopeActors }>({
  scopeActors: async ({}, use, testInfo) => {
    await provideScopeActors(new ScopeActors(scopePrefix(testInfo), licensedOwner), use, testInfo);
  },
});

export { expect };
