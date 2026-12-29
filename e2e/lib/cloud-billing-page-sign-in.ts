import { request } from '@playwright/test';
import { test as base, expect, signInThroughPage } from './page-sign-in';
import { E2E } from './env';
import { provisionActor } from './provisioning';

// The Cloud-billing customer, signing in through the page: lib/page-sign-in's test (the browser starts
// signed out; a flow calls signInThroughPage), with the browser and the worker-scoped actor's API
// client both sending the Cloud-billing User-Agent. The test image answers that identity, and only it,
// as a Cloud deployment (e2e/stack/backend/e2e_google.py: GoogleFixtureDeploymentInfoView), so Settings
// shows Usage & Billing, Plans & Pricing and Billing. An organization a flow seeds through
// /usage/e2e/billing-v2/state/ is then served the Billing V2 fixture (plans, add-ons, checkout, card).
// Every other organization and browser keeps the stack's OSS answers.
//
// Not built on lib/cloud-billing-customer: that extends lib/fixtures, whose context puts a session into
// the browser, so a browser test on it is off the customer's journey (writing-e2e-flows SKILL.md, "The
// journey rule"; scripts/journey-check.mjs reports it).

// Same value as CLOUD_BILLING_USER_AGENT in lib/cloud-billing-customer.ts and in
// e2e/stack/backend/e2e_google.py; change them together. Copied, not imported: importing
// lib/cloud-billing-customer also loads lib/fixtures, which lib/page-sign-in keeps out of a flow that
// signs in through the page.
const CLOUD_BILLING_USER_AGENT = 'FutureAGI-E2E-Cloud-Billing';

// Copied from lib/page-sign-in.ts. accounts/views/workspace_management.py ManageTeamView.post, the
// organization setup step: names the organization and clears Organization.is_new, so signing in lands
// in the app instead of /auth/jwt/setup-org.
const ORG_SETUP = '/accounts/team/users/';

export const test = base.extend({
  // The browser's User-Agent: every page load and API call the app makes carries it.
  userAgent: CLOUD_BILLING_USER_AGENT,

  // Overrides only the worker-scoped actor. probe takes `actor` by name, so its API reads carry the
  // same User-Agent. A different worker-fixture set gets its own workers, so this actor never serves an
  // ordinary page sign-in spec.
  actor: [async ({}, use, workerInfo) => {
    const req = await request.newContext({ baseURL: E2E.apiUrl, userAgent: CLOUD_BILLING_USER_AGENT });
    try {
      const actor = await provisionActor(req, `cloudbill-p${workerInfo.workerIndex}`);
      await actor.api.post(ORG_SETUP, { org_name: `e2e-cloudbill-p${workerInfo.workerIndex}-org-${Date.now().toString(36)}` });
      await use(actor);
    } finally { await req.dispose(); }
  }, { scope: 'worker' }],
});

export { expect, signInThroughPage };
