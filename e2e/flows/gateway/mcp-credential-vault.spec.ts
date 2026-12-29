import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const CREDENTIALS_PATH = '/agentcc/mcp/credentials/';
const PROBE_PATH = '/agentcc/mcp/probe/';
const ORG_CONFIGS_PATH = '/agentcc/org-configs/';

interface CredentialRecord {
  id: string;
  server_id: string;
  scope: string;
  kind: string;
  status: string;
  version: number;
  has_value: boolean;
  rotated_at: string | null;
  gateway_synced?: boolean | null;
}

interface CredentialWriteEnvelope {
  status: boolean;
  result: CredentialRecord;
}

interface CredentialListEnvelope {
  count: number;
  results: CredentialRecord[];
}

test(
  'GW-E2E-040: org admin creates, lists, rotates, probes with origin check, and revokes an MCP vault credential',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-040',
      area: 'gateway',
      userGoal:
        'An organization gateway admin stores, rotates, origin-checks on probe, and revokes a write-only MCP server credential in the vault',
      steps: [
        'register an HTTPS MCP server in the organization active gateway config',
        'create a shared bearer credential via POST /agentcc/mcp/credentials/ and verify the secret is never echoed',
        'list credentials via GET /agentcc/mcp/credentials/ filtered by server_id and verify write-only metadata',
        'rotate the credential via POST /agentcc/mcp/credentials/{credential_id}/rotate/ and verify version increments',
        'send POST /agentcc/mcp/probe/ with mismatched origin and conflicting auth+credential_id and verify 400 refusals',
        'revoke the credential via DELETE /agentcc/mcp/credentials/{credential_id}/ and verify use-managed rejects a non-managed server',
      ],
      backendChecks: [
        'POST /agentcc/mcp/credentials/ returns 201 with encrypted storage metadata and never echoes plaintext secrets',
        'GET /agentcc/mcp/credentials/?server_id=... returns the org credential without secret values',
        'POST /agentcc/mcp/credentials/{credential_id}/rotate/ increments version to 2 and records rotated_at',
        'POST /agentcc/mcp/probe/ refuses mismatched origin URLs and simultaneous auth + credential_id payloads with 400',
        'DELETE /agentcc/mcp/credentials/{credential_id}/ transitions status to revoked and non-fagi use-managed returns 400',
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    const suffix = `${testInfo.workerIndex}${Date.now().toString(36).slice(-5)}`;
    const serverId = `vault-e2e-${suffix}`;
    const serverUrl = `https://mcp-vault-${suffix}.example.test/mcp`;
    const initialSecret = `e2e-mcp-initial-secret-${suffix}`;
    const rotatedSecret = `e2e-mcp-rotated-secret-${suffix}`;

    await test.step('register an HTTPS MCP server in org config', async () => {
      const cfgReply = await actor.api.request('post', ORG_CONFIGS_PATH, {
        data: {
          mcp: {
            servers: {
              [serverId]: {
                url: serverUrl,
                transport: 'http',
              },
            },
          },
          change_description: `GW-E2E-040 seed server ${serverId}`,
        },
      });
      expect([200, 201]).toContain(cfgReply.status);
    });

    let credentialId = '';
    await test.step('create a write-only shared bearer credential', async () => {
      const reply = await actor.api.request<CredentialWriteEnvelope>(
        'post',
        CREDENTIALS_PATH,
        {
          data: {
            server_id: serverId,
            kind: 'bearer',
            value: initialSecret,
            label: `E2E ${serverId}`,
          },
        },
      );
      expect(reply.status).toBe(201);
      expect(reply.body.status).toBe(true);
      expect(reply.body.result.server_id).toBe(serverId);
      expect(reply.body.result.kind).toBe('bearer');
      expect(reply.body.result.status).toBe('active');
      expect(reply.body.result.version).toBe(1);
      expect(reply.body.result.has_value).toBe(true);
      expect(JSON.stringify(reply.body)).not.toContain(initialSecret);
      credentialId = reply.body.result.id;
    });

    await test.step('list credentials filtered by server_id without secret leakage', async () => {
      const list = await actor.api.get<CredentialListEnvelope>(
        CREDENTIALS_PATH,
        { server_id: serverId },
      );
      expect(list.count).toBeGreaterThanOrEqual(1);
      const match = list.results.find((row) => row.id === credentialId);
      expect(match).toBeDefined();
      expect(match?.status).toBe('active');
      expect(match?.has_value).toBe(true);
      expect(JSON.stringify(list)).not.toContain(initialSecret);
    });

    await test.step('rotate credential in place and verify version increments', async () => {
      const rotated = await actor.api.request<CredentialWriteEnvelope>(
        'post',
        `${CREDENTIALS_PATH}${encodeURIComponent(credentialId)}/rotate/`,
        { data: { value: rotatedSecret } },
      );
      expect(rotated.status).toBe(200);
      expect(rotated.body.result.id).toBe(credentialId);
      expect(rotated.body.result.version).toBe(2);
      expect(rotated.body.result.rotated_at).not.toBeNull();
      expect(JSON.stringify(rotated.body)).not.toContain(rotatedSecret);
    });

    await test.step('verify probe refuses origin mismatch and dual auth payloads', async () => {
      const mismatch = await actor.api.request('post', PROBE_PATH, {
        data: {
          url: 'https://other-origin.example.invalid/mcp',
          credential_id: credentialId,
        },
      });
      expect(mismatch.status).toBe(400);

      const dualAuth = await actor.api.request('post', PROBE_PATH, {
        data: {
          url: serverUrl,
          credential_id: credentialId,
          auth: { type: 'bearer', value: 'inline-not-allowed-with-id' },
        },
      });
      expect(dualAuth.status).toBe(400);
    });

    await test.step('revoke credential and verify non-managed use-managed refusal', async () => {
      const revoked = await actor.api.request<CredentialWriteEnvelope>(
        'delete',
        `${CREDENTIALS_PATH}${encodeURIComponent(credentialId)}/`,
      );
      expect(revoked.status).toBe(200);
      expect(revoked.body.result.status).toBe('revoked');

      const useManaged = await actor.api.request(
        'post',
        `${CREDENTIALS_PATH}${encodeURIComponent(serverId)}/use-managed/`,
        { data: {} },
      );
      expect(useManaged.status).toBe(400);
    });
  },
);
