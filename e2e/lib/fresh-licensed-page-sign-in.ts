import { test as base, request } from '@playwright/test';
import { E2E } from './env';
import { expect, signInThroughPage } from './licensed-page-sign-in';
import { provisionActor, type TestActor } from './provisioning';
import { StateProbe } from './state-probe';

// The licensed page sign-in with an organization of the test's own, as lib/fresh-actor.ts is for
// lib/fixtures: for a flow that starts from what a new customer has not got yet (INSIGHTSHUB-E2E-028: no
// agent in the workspace), which the worker-scoped actor of lib/licensed-page-sign-in.ts cannot promise,
// since every spec of a worker shares it. The browser starts signed out; the flow calls
// signInThroughPage(page, actor).

// Copied, as lib/licensed-page-sign-in.ts copies them and says why: the prefix the test image licenses an
// organization by, and the organization setup step that lets signing in land in the app.
const LICENSED_EMAIL_PREFIX = 'e2e-licensed-';
const ORG_SETUP = '/accounts/team/users/';

export const test = base.extend<{ actor: TestActor; probe: StateProbe }>({
  actor: async ({}, use, testInfo) => {
    const req = await request.newContext({ baseURL: E2E.apiUrl });
    try {
      const actor = await provisionActor(req, `licensed-f${testInfo.workerIndex}`);
      if (!actor.email.startsWith(LICENSED_EMAIL_PREFIX)) {
        throw new Error(`fresh licensed page sign-in: ${actor.email} lacks ${LICENSED_EMAIL_PREFIX}`);
      }
      await actor.api.post(ORG_SETUP, { org_name: `e2e-licensed-f${testInfo.workerIndex}-org-${Date.now().toString(36)}` });
      await testInfo.attach('fresh-actor', { contentType: 'application/json', body: JSON.stringify({
        email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
      await use(actor);
    } finally { await req.dispose(); }
  },
  probe: async ({ actor }, use) => {
    const probe = new StateProbe({ api: actor.api, pgUrl: E2E.pgUrl, chUrl: E2E.chUrl, chDatabase: E2E.chDatabase,
      chPassword: E2E.chPassword, catalogChUrl: E2E.catalogChUrl, catalogChDatabase: E2E.catalogChDatabase });
    try { await use(probe); } finally { await probe.dispose(); }
  },
});

export { expect, signInThroughPage };
