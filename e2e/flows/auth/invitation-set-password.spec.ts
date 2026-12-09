import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';

const UI_READY = 60_000;

test('AUTH-E2E-021: an invited member sets a password and signs in', {
  tag: '@flow',
  annotation: flowAnnotation({
    id: 'AUTH-E2E-021', area: 'auth',
    userGoal: 'Join the inviting organization using a password that meets the displayed requirements.',
    steps: ['open a new member invitation signed out', 'enter and confirm a password with a slash but no digit',
      'submit the form and reach organization setup'],
    backendChecks: ['the browser signs in as the invited email in the inviting organization'],
  }),
}, async ({ page, request }) => {
  test.setTimeout(240_000);
  const owner = await provisionActor(request, 'invite-owner');
  const email = `member-${owner.email}`;
  const { result } = await owner.api.post<{ result: { invites: { email: string; invite_link: string }[] } }>(
    '/accounts/organization/invite/', { emails: [email], org_level: 3,
      workspace_access: [{ workspace_id: owner.workspaceId, level: 3 }] });
  const invite = result.invites.find(item => item.email === email);
  if (!invite) throw new Error('Expected a link for the invited member');

  await page.goto(new URL(invite.invite_link, E2E.appUrl).pathname);
  const password = 'Cedar/Meadow';
  await page.getByLabel('Password', { exact: true }).fill(password, { timeout: UI_READY });
  await page.getByLabel('Confirm Password', { exact: true }).fill(password);
  // The invitation page leaves with a full page load once the password is set,
  // so read the signed-in account from the user-info call the new page makes.
  const accountCalls: Response[] = [];
  page.on('response', r => {
    if (new URL(r.url()).pathname === '/accounts/user-info/' && r.request().method() === 'GET') {
      accountCalls.push(r);
    }
  });
  await page.getByRole('button', { name: 'Set Password & Continue' }).click();
  await expect(page).toHaveURL(/\/auth\/jwt\/setup-org\b/, { timeout: UI_READY });
  const readAccount = async () => {
    for (const call of [...accountCalls].reverse()) {
      if (call.status() !== 200) continue;
      try {
        return await call.json();
      } catch {
        // A response from the page that was replaced has no readable body.
      }
    }
    return undefined;
  };
  await expect.poll(async () => (await readAccount())?.email, { timeout: UI_READY }).toBe(email);
  const account = await readAccount();
  expect(account.organization.id).toBe(owner.organizationId);
});
