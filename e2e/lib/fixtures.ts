import { randomUUID } from 'node:crypto';
import { expect, request as pwRequest } from '@playwright/test';
import { test as base } from './trace-hygiene/fixture';
import { E2E } from './env';
import { provisionActor, TestActor } from './provisioning';
import { authInitScript } from './auth';
import { StateProbe } from './state-probe';
import { inviteOrgMember } from './org-member';
import { withSecondMemberSession, type SecondMemberSession } from './second-member-session.mjs';

type WorkerFixtures = { actor: TestActor };
type TestFixtures = { probe: StateProbe; secondMember: SecondMemberSession };

export const test = base.extend<TestFixtures, WorkerFixtures>({
  actor: [async ({}, use, workerInfo) => {
    const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
    const actor = await provisionActor(req, `w${workerInfo.workerIndex}`);
    await use(actor);
    await req.dispose();
  // Above the 120s default: on local Standalone provisionActor also seeds the demo workspace (Django start + --wait 120).
  }, { scope: 'worker', timeout: 300_000 }],

  context: async ({ context, actor }, use) => {
    await context.addInitScript(authInitScript, {
      access: actor.tokens.access,
      refresh: actor.tokens.refresh,
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    });
    await use(context);
  },

  // Lazy, per-test and independent of the owner context. The walk signs each
  // actor in to the connector separately, using its own page and session.
  secondMember: async ({ actor, browser }, use) => {
    await withSecondMemberSession(browser,
      () => inviteOrgMember(actor, `catalog-member-${randomUUID()}`, 3, { separateLogin: true }), use);
  },

  probe: async ({ actor }, use) => {
    const probe = new StateProbe({ api: actor.api, chUrl: E2E.chUrl,
      chDatabase: E2E.chDatabase, chPassword: E2E.chPassword, pgUrl: E2E.pgUrl,
      catalogChUrl: E2E.catalogChUrl, catalogChDatabase: E2E.catalogChDatabase });
    await use(probe);
    await probe.dispose();
  },
});

export { expect };
