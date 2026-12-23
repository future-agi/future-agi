import { test, expect } from '../../lib/fixtures';
import { ApiClient, Tokens } from '../../lib/api-client';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;
const CREATE_KEY = '/accounts/key/generate_secret_key/';
const CREDENTIALS_LIST = '/accounts/credentials-since-invite/';
const CREDENTIAL_REVOKE = '/accounts/credentials-since-invite/revoke/';
const CREDENTIAL_REVOKE_ALL = '/accounts/credentials-since-invite/revoke-all/';

interface CreatedKey {
  status: boolean;
  result: { key_id: string; api_key: string; secret_key: string };
}

interface CredentialItem {
  id: string;
  kind: string;
  name: string;
  label: string;
  created_at: string;
}

interface CredentialsListResponse {
  since: string | null;
  mailbox_confirmed: boolean;
  items: CredentialItem[];
}

interface RevokeResponse {
  revoked: number;
}

test('AUTH-E2E-030: an invited member reviews and revokes API keys made after setting an invite-link password', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-030',
    area: 'auth',
    userGoal: 'Review API keys created after an invite-link password was set, verify API-key auth cannot call the review endpoint, and revoke keys individually and in bulk.',
    steps: [
      'invite a new member and set their password through the invitation link in a signed-out browser context',
      'sign in as the invited member and create two personal API keys',
      'confirm GET /accounts/credentials-since-invite/ refuses API-key auth with 403',
      'confirm GET /accounts/credentials-since-invite/ lists both keys by name without secrets',
      'revoke the first key via POST /accounts/credentials-since-invite/revoke/ and the rest via revoke-all/',
    ],
    backendChecks: [
      'accept_invitation_mail stamps invite_password_set_at on the invited user so GET /accounts/credentials-since-invite/ returns a non-null since timestamp and both newly created keys.',
      'Calling GET /accounts/credentials-since-invite/ with an organization API key returns HTTP 403.',
      'POST /accounts/credentials-since-invite/revoke/ and revoke-all/ disable the targeted keys in Postgres accounts_orgapikey.',
    ],
  }),
}, async ({ actor, browser, request, probe }, testInfo) => {
  test.setTimeout(240_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const memberEmail = `member-creds-${suffix}-${actor.email}`;
  const { result } = await actor.api.post<{
    result: { invites: { email: string; invite_link: string }[] };
  }>('/accounts/organization/invite/', {
    emails: [memberEmail],
    org_level: 3,
    workspace_access: [{ workspace_id: actor.workspaceId, level: 3 }],
  });
  const invite = result.invites.find((item) => item.email === memberEmail);
  if (!invite) throw new Error('Expected an invite link for the invited member');

  const password = 'Cedar/Meadow';
  await test.step('set the invited account password through the invitation page', async () => {
    const signedOut = await browser.newContext({ baseURL: E2E.appUrl });
    try {
      const invitePage = await signedOut.newPage();
      await invitePage.goto(new URL(invite.invite_link, E2E.appUrl).pathname);
      await invitePage.getByLabel('Password', { exact: true }).fill(password, { timeout: UI_READY });
      await invitePage.getByLabel('Confirm password', { exact: true }).fill(password);
      await invitePage.getByRole('button', { name: 'Set password & continue' }).click();
      await expect(invitePage).toHaveURL(/\/auth\/jwt\/setup-org\b/, { timeout: UI_READY });
    } finally {
      await signedOut.close();
    }
  });

  const anon = new ApiClient(request, E2E.apiUrl);
  const tokens = await anon.post<Tokens>('/accounts/token/', {
    email: memberEmail,
    password,
    remember_me: true,
  });
  const memberApi = anon.withAuth(tokens, actor.organizationId, actor.workspaceId);

  const keyOneName = `e2e-invite-key-1-${suffix}`;
  const keyTwoName = `e2e-invite-key-2-${suffix}`;
  const keyOne = (await memberApi.post<CreatedKey>(CREATE_KEY, { key_name: keyOneName })).result;
  const keyTwo = (await memberApi.post<CreatedKey>(CREATE_KEY, { key_name: keyTwoName })).result;

  await test.step('API-key auth is refused on the account review endpoint', async () => {
    const refused = await request.get(`${E2E.apiUrl}${CREDENTIALS_LIST}`, {
      headers: {
        'X-Organization-Id': actor.organizationId,
        'X-Workspace-Id': actor.workspaceId,
        'X-Api-Key': keyOne.api_key,
        'X-Secret-Key': keyOne.secret_key,
      },
      failOnStatusCode: false,
    });
    expect(refused.status()).toBe(403);
  });

  await test.step('browser session lists both keys created since the invite password', async () => {
    const listing = await memberApi.request<CredentialsListResponse>('get', CREDENTIALS_LIST);
    expect(listing.status).toBe(200);
    expect(listing.body.since).toBeTruthy();
    const names = listing.body.items.map((item) => item.name);
    expect(names).toContain(keyOneName);
    expect(names).toContain(keyTwoName);
    const raw = JSON.stringify(listing.body);
    expect(raw).not.toContain(keyOne.secret_key);
    expect(raw).not.toContain(keyTwo.secret_key);
  });

  await test.step('revoke one key individually and the remaining key with revoke-all', async () => {
    const one = await memberApi.request<RevokeResponse>('post', CREDENTIAL_REVOKE, {
      data: { kind: 'api_key', id: keyOne.key_id },
    });
    expect(one.status).toBe(200);
    expect(one.body.revoked).toBe(1);

    const rest = await memberApi.request<RevokeResponse>('post', CREDENTIAL_REVOKE_ALL, {
      data: {},
    });
    expect(rest.status).toBe(200);
    // revoke-all re-disables every listed API key (including already-disabled ones)
    // so collector cache eviction still runs for both keys created since the invite.
    expect(rest.body.revoked).toBe(2);
  });

  await test.step('Postgres records both keys as disabled', async () => {
    const rows = await probe.pg<{ id: string; enabled: boolean }>(
      'SELECT id::text AS id, enabled FROM accounts_orgapikey WHERE id::text IN ($1, $2)',
      [keyOne.key_id, keyTwo.key_id],
    );
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      expect(row.enabled).toBe(false);
    }
  });
});
