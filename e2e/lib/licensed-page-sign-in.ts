import { request } from '@playwright/test';
import { test as base, expect, signInThroughPage } from './page-sign-in';
import { E2E } from './env';
import { provisionActor } from './provisioning';

// The licensed customer, signing in through the page: lib/page-sign-in's test (the browser starts
// signed out; a flow calls signInThroughPage), with only its worker-scoped actor replaced by one whose
// email starts with the licensed prefix, as lib/licensed-customer.ts replaces lib/fixtures' actor. The
// test image allows Instant eval, Insights and the Turing models only for an organization one of whose
// members signed up that way (e2e/stack/backend/settings_e2e.py, E2E_LICENSED_FEATURES and
// _e2e_licensed_org); every other org keeps the stack's unlicensed answer.
//
// Not built on lib/licensed-customer: that extends lib/fixtures, whose context puts a session into the
// browser, so a browser test on it is off the customer's journey (writing-e2e-flows SKILL.md, "The
// journey rule"; scripts/journey-check.mjs reports it).

// Same value as LICENSED_EMAIL_PREFIX in lib/licensed-customer.ts and E2E_LICENSED_EMAIL_PREFIX in
// e2e/stack/backend/settings_e2e.py; change all three together. Copied, not imported: importing
// lib/licensed-customer also loads lib/fixtures and lib/backend-request, which lib/page-sign-in keeps
// out of a flow that signs in through the page, and adds them to the imports journey-check reads.
const LICENSED_EMAIL_PREFIX = 'e2e-licensed-';

// Copied from lib/page-sign-in.ts. accounts/views/workspace_management.py ManageTeamView.post, the
// organization setup step (as flows/auth/logout-clears-previous-account.spec.ts uses it): names the
// organization and clears Organization.is_new, so signing in lands in the app instead of
// /auth/jwt/setup-org.
const ORG_SETUP = '/accounts/team/users/';

export const test = base.extend({
  // Overrides only the worker-scoped actor. probe takes `actor` by name, so it follows it. A different
  // worker-fixture set gets its own workers, so this actor never serves an ordinary page sign-in spec.
  actor: [async ({}, use, workerInfo) => {
    const req = await request.newContext({ baseURL: E2E.apiUrl });
    try {
      const actor = await provisionActor(req, `licensed-p${workerInfo.workerIndex}`);
      if (!actor.email.startsWith(LICENSED_EMAIL_PREFIX)) {
        throw new Error(`licensed page sign-in: ${actor.email} lacks ${LICENSED_EMAIL_PREFIX}`);
      }
      await actor.api.post(ORG_SETUP, { org_name: `e2e-licensed-p${workerInfo.workerIndex}-org-${Date.now().toString(36)}` });
      await use(actor);
    } finally { await req.dispose(); }
  }, { scope: 'worker' }],
});

export { expect, signInThroughPage };
