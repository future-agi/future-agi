import { test as base, expect, request, type Page } from '@playwright/test';
import { E2E } from './env';
import { provisionActor, type TestActor } from './provisioning';
import { StateProbe } from './state-probe';

// Signing in through the page, as a customer does. The worker-scoped actor is provisioned over the API,
// as in lib/fixtures, but the browser gets no session: no init script, cookies or saved storage state.
// A flow opens the sign-in page with signInThroughPage and types the actor's email and password.
//
// Built on @playwright/test directly, not on lib/backend-request: that chain also loads the skills
// screenshot redaction and the backend transport, which a flow signing in through the page does not need.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// accounts/views/workspace_management.py ManageTeamView.post, the organization setup step (as
// flows/auth/logout-clears-previous-account.spec.ts uses it): names the organization and clears
// Organization.is_new, so signing in lands in the app instead of /auth/jwt/setup-org.
const ORG_SETUP = '/accounts/team/users/';

type WorkerFixtures = { actor: TestActor };
type TestFixtures = { probe: StateProbe };

export const test = base.extend<TestFixtures, WorkerFixtures>({
  actor: [async ({}, use, workerInfo) => {
    const req = await request.newContext({ baseURL: E2E.apiUrl });
    try {
      const actor = await provisionActor(req, `p${workerInfo.workerIndex}`);
      await actor.api.post(ORG_SETUP, { org_name: `e2e-p${workerInfo.workerIndex}-org-${Date.now().toString(36)}` });
      await use(actor);
    } finally { await req.dispose(); }
  }, { scope: 'worker' }],

  probe: async ({ actor }, use) => {
    const probe = new StateProbe({ api: actor.api, chUrl: E2E.chUrl,
      chDatabase: E2E.chDatabase, chPassword: E2E.chPassword, pgUrl: E2E.pgUrl,
      catalogChUrl: E2E.catalogChUrl, catalogChDatabase: E2E.catalogChDatabase });
    try { await use(probe); } finally { await probe.dispose(); }
  },
});

export { expect };

/**
 * Opens the sign-in page, types the email and password, and presses Continue, then waits until the
 * app has left /auth/. Throws, naming the page it is still on, when sign-in does not get through
 * (a wrong password, or a sign-in step this helper does not handle, such as two-factor).
 * Locators pinned from flows/auth/login.spec.ts.
 */
export async function signInThroughPage(page: Page, who: { email: string; password: string },
  opts: { timeout?: number } = {}): Promise<void> {
  const timeout = opts.timeout ?? UI_READY;
  // The form being ready to type into is the readiness signal, not the window 'load' event: on the
  // loaded CI stack 'load' waits on every subresource of the app shell with no deadline of its own,
  // and a flow could spend its whole step budget inside goto (SKILLS-E2E-006, SKILLS-E2E-134 timed out
  // in sign-in on CI).
  await page.goto('/auth/jwt/login', { waitUntil: 'domcontentloaded', timeout });
  await expect(page.getByLabel(/email/i)).toBeEditable({ timeout });
  await page.getByLabel(/email/i).fill(who.email);
  await page.getByLabel('Password', { exact: true }).fill(who.password);
  await page.getByRole('button', { name: 'Log in', exact: true }).click();
  try {
    await page.waitForURL(url => !url.pathname.startsWith('/auth/'), { timeout });
  } catch {
    throw new Error(`signInThroughPage: still on ${new URL(page.url()).pathname} ${timeout} ms after Continue `
      + '(a wrong email or password, or a sign-in step this helper does not handle)');
  }
}
