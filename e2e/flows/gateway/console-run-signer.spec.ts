import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const AUTHORIZATIONS_PATH = '/agentcc/console-run/authorizations/';
const SIGN_PATH = '/agentcc/console-run/sign/';
const DUMMY_SHA256 = '0'.repeat(64);

test('GW-E2E-052: console-run authorization and signer routes fail closed without interactive session or registered Ed25519 assertion', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-052',
    area: 'gateway',
    userGoal: 'Console-run authorization and signing routes refuse non-interactive callers and missing or forged agent-service Ed25519 assertions without issuing tokens or grants.',
    steps: [
      'post a console-run authorization request using an organization API key instead of an interactive session',
      'post a console-run sign request with no X-Omega-EE-Assertion header',
      'post a console-run sign request with a malformed X-Omega-EE-Assertion header',
    ],
    backendChecks: [
      'Authorization refuses non-interactive credentials with HTTP 403 and no run_authorization token.',
      'Sign refuses missing and forged assertions with HTTP 401 assertion_rejected and no grant or envelope.',
    ],
  }),
}, async ({ actor }, testInfo) => {
  await testInfo.attach('seeded', {
    contentType: 'application/json',
    body: JSON.stringify({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    }),
  });

  await test.step('refuse non-interactive API key on /agentcc/console-run/authorizations/', async () => {
    const reply = await actor.api.request<{ code?: string; result?: unknown }>(
      'post',
      AUTHORIZATIONS_PATH,
      {
        data: { models: ['gpt-4o-mini'] },
        headers: {
          Authorization: '',
          'X-Api-Key': actor.apiKey,
          'X-Secret-Key': actor.secretKey,
        },
      },
    );
    expect(reply.status).toBe(403);
    expect(reply.body?.code).toBe('console_run_session_required');
    expect(JSON.stringify(reply.body)).not.toContain('run_authorization');
  });

  await test.step('refuse missing assertion header on /agentcc/console-run/sign/', async () => {
    const reply = await actor.api.request<{ code?: string; result?: unknown }>(
      'post',
      SIGN_PATH,
      {
        data: {
          run_authorization: 'fe1r.invalid.mac',
          route: '/-/delegated/v1/chat/completions',
          method: 'POST',
          body_sha256: DUMMY_SHA256,
          model: 'gpt-4o-mini',
        },
      },
    );
    expect(reply.status).toBe(401);
    expect(reply.body?.code).toBe('assertion_rejected');
    expect(JSON.stringify(reply.body)).not.toContain('"envelope"');
  });

  await test.step('refuse forged assertion header on /agentcc/console-run/sign/', async () => {
    const reply = await actor.api.request<{ code?: string; result?: unknown }>(
      'post',
      SIGN_PATH,
      {
        data: {
          run_authorization: 'fe1r.invalid.mac',
          route: '/-/delegated/v1/chat/completions',
          method: 'POST',
          body_sha256: DUMMY_SHA256,
          model: 'gpt-4o-mini',
        },
        headers: {
          'X-Omega-EE-Assertion': 'eyJhbGciOiJub25lIn0.e30.sig',
        },
      },
    );
    expect(reply.status).toBe(401);
    expect(reply.body?.code).toBe('assertion_rejected');
    expect(JSON.stringify(reply.body)).not.toContain('"grant"');
  });
});
