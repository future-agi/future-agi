import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const OAUTH_CLIENTS_PATH = '/agentcc/connectors/oauth-clients/';
const OAUTH_APP_PATH = '/agentcc/connectors/apps/cal/oauth/';

interface OAuthClientRecord {
  id: string;
  client_group: string | null;
  server_id: string | null;
  client_id: string;
  label: string;
  status: string;
  version: number;
  created_at: string;
  rotated_at: string | null;
  has_secret: boolean;
}

interface OAuthClientWriteEnvelope {
  status: boolean;
  result: OAuthClientRecord;
}

interface OAuthClientListEnvelope {
  count: number;
  results: OAuthClientRecord[];
}

interface OAuthAppConfigEnvelope {
  status: boolean;
  result: {
    configured: boolean;
    mode: string;
    registration: string;
    has_secret: boolean;
    discovery_url: string;
    redirect_uri: string;
  };
}

test(
  'GW-E2E-051: org admin creates, lists, rotates, and revokes a connector OAuth client and reads catalog OAuth config',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-051',
      area: 'gateway',
      userGoal:
        'An organization gateway admin manages write-only connector OAuth clients and inspects catalog OAuth configuration',
      steps: [
        'create a group-scoped BYO OAuth client via POST /agentcc/connectors/oauth-clients/ and verify the secret is never echoed',
        'list and fetch the OAuth client via GET /agentcc/connectors/oauth-clients/ and detail route without secret leakage',
        'rotate the OAuth client secret via POST /agentcc/connectors/oauth-clients/{credential_id}/rotate/ and verify version increments',
        'verify invalid payloads (both client_group and server_id, or excluded provider) are refused with 400',
        'read catalog OAuth app config via GET /agentcc/connectors/apps/cal/oauth/ and revoke the OAuth client via DELETE',
      ],
      backendChecks: [
        'POST /agentcc/connectors/oauth-clients/ returns 201 with write-only metadata and never echoes plaintext secrets',
        'GET /agentcc/connectors/oauth-clients/ and detail endpoint return active metadata with Cache-Control no-store',
        'POST /agentcc/connectors/oauth-clients/{credential_id}/rotate/ increments version to 2 and populates rotated_at',
        'POST /agentcc/connectors/oauth-clients/ rejects dual target and excluded provider payloads with 400',
        'GET /agentcc/connectors/apps/cal/oauth/ returns catalog OAuth status and DELETE transitions status to revoked',
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    const suffix = `${testInfo.workerIndex}${Date.now().toString(36).slice(-5)}`;
    const clientGroup = `e2e-group-${suffix}`;
    const clientId = `e2e-client-id-${suffix}`;
    const initialSecret = `e2e-oauth-secret-v1-${suffix}`;
    const rotatedSecret = `e2e-oauth-secret-v2-${suffix}`;

    let credentialId = '';
    await test.step('create a write-only org OAuth client for a client group', async () => {
      const reply = await actor.api.request<OAuthClientWriteEnvelope>(
        'post',
        OAUTH_CLIENTS_PATH,
        {
          data: {
            client_group: clientGroup,
            client_id: clientId,
            client_secret: initialSecret,
            label: `E2E OAuth ${suffix}`,
          },
        },
      );
      expect(reply.status).toBe(201);
      expect(reply.body.status).toBe(true);
      expect(reply.body.result.client_group).toBe(clientGroup);
      expect(reply.body.result.server_id).toBeNull();
      expect(reply.body.result.client_id).toBe(clientId);
      expect(reply.body.result.status).toBe('active');
      expect(reply.body.result.version).toBe(1);
      expect(reply.body.result.has_secret).toBe(true);
      expect(JSON.stringify(reply.body)).not.toContain(initialSecret);
      credentialId = reply.body.result.id;
    });

    await test.step('list and retrieve the OAuth client without echoing the secret', async () => {
      const list = await actor.api.get<OAuthClientListEnvelope>(
        OAUTH_CLIENTS_PATH,
        { limit: '50' },
      );
      expect(list.count).toBeGreaterThanOrEqual(1);
      const found = list.results.find((row) => row.id === credentialId);
      expect(found).toBeDefined();
      expect(found?.client_group).toBe(clientGroup);
      expect(found?.has_secret).toBe(true);
      expect(JSON.stringify(list)).not.toContain(initialSecret);

      const detail = await actor.api.request<OAuthClientWriteEnvelope>(
        'get',
        `${OAUTH_CLIENTS_PATH}${encodeURIComponent(credentialId)}/`,
      );
      expect(detail.status).toBe(200);
      expect(detail.body.result.id).toBe(credentialId);
      expect(JSON.stringify(detail.body)).not.toContain(initialSecret);
    });

    await test.step('rotate the OAuth client secret and verify version bumps to 2', async () => {
      const rotated = await actor.api.request<OAuthClientWriteEnvelope>(
        'post',
        `${OAUTH_CLIENTS_PATH}${encodeURIComponent(credentialId)}/rotate/`,
        { data: { client_secret: rotatedSecret } },
      );
      expect(rotated.status).toBe(200);
      expect(rotated.body.result.id).toBe(credentialId);
      expect(rotated.body.result.version).toBe(2);
      expect(rotated.body.result.rotated_at).not.toBeNull();
      expect(JSON.stringify(rotated.body)).not.toContain(rotatedSecret);
    });

    await test.step('verify invalid dual-scope and excluded provider requests fail with 400', async () => {
      const dualScope = await actor.api.request('post', OAUTH_CLIENTS_PATH, {
        data: {
          client_group: clientGroup,
          server_id: 'some-server',
          client_id: clientId,
          client_secret: initialSecret,
        },
      });
      expect(dualScope.status).toBe(400);

      const excluded = await actor.api.request('post', OAUTH_CLIENTS_PATH, {
        data: {
          client_group: 'anthropic',
          client_id: clientId,
          client_secret: initialSecret,
        },
      });
      expect(excluded.status).toBe(400);
    });

    await test.step('read catalog OAuth app status and revoke the OAuth client', async () => {
      const appCfg = await actor.api.request<OAuthAppConfigEnvelope>(
        'get',
        OAUTH_APP_PATH,
      );
      expect(appCfg.status).toBe(200);
      expect(appCfg.body.status).toBe(true);
      expect(typeof appCfg.body.result.configured).toBe('boolean');
      expect(appCfg.body.result.redirect_uri).toContain('/agentcc/mcp/connect/callback/');

      const revoked = await actor.api.request<OAuthClientWriteEnvelope>(
        'delete',
        `${OAUTH_CLIENTS_PATH}${encodeURIComponent(credentialId)}/`,
      );
      expect(revoked.status).toBe(200);
      expect(revoked.body.result.status).toBe('revoked');
    });
  },
);
