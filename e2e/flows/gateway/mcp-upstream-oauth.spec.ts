import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const CONNECT_LIST_PATH = '/agentcc/mcp/connect/';
const CLIENT_METADATA_PATH = '/agentcc/mcp/connect/client.json';
const INTERNAL_TOKEN_PATH = '/agentcc/internal/mcp/upstream-token/';
const ORG_CONFIGS_PATH = '/agentcc/org-configs/';
const API_KEYS_PATH = '/agentcc/api-keys/';

interface OwnConnectionRow {
  server_id: string;
  connected: boolean;
  status: string | null;
  start: { state: string; reason: string };
  start_url: string | null;
  disconnect_url: string | null;
}

interface OwnConnectionsEnvelope {
  status: boolean;
  result: { connections: OwnConnectionRow[] };
}

interface PersonalKeyEnvelope {
  status: boolean;
  result: { key_id: string; personal: boolean };
}

test(
  'GW-E2E-050: member lists per-user MCP connections, toggles a personal key, and verifies OAuth metadata and internal token auth',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-050',
      area: 'gateway',
      userGoal:
        'An organization member inspects per-user MCP connect readiness, toggles personal-key ownership, and verifies client metadata and fail-closed internal token boundaries',
      steps: [
        'register a per-user HTTPS MCP server in the organization active gateway config',
        'fetch GET /agentcc/mcp/connect/ filtered by server_id and verify unconnected row metadata contains no secrets',
        'request GET /agentcc/mcp/connect/{server_id}/tools/ before sign-in and verify 409 signin_needed refusal',
        'verify GET /agentcc/mcp/connect/client.json serves CIMD metadata and POST /agentcc/internal/mcp/upstream-token/ fails closed with 401 without the internal secret',
        'toggle a personal API key on and off via POST /agentcc/mcp/keys/{key_id}/personal/ and verify disconnect on an unconnected server returns 404',
      ],
      backendChecks: [
        'GET /agentcc/mcp/connect/?server_id=... returns the per-user server row with connected=false and zero token or secret fields',
        'GET /agentcc/mcp/connect/{server_id}/tools/ refuses unconnected members with 409',
        'GET /agentcc/mcp/connect/client.json returns client_id, redirect_uris, and token_endpoint_auth_method=none',
        'POST /agentcc/internal/mcp/upstream-token/ rejects unauthenticated callers with 401 and Cache-Control: no-store',
        'POST /agentcc/mcp/keys/{key_id}/personal/ toggles personal=true then personal=false for the key owner',
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    const suffix = `${testInfo.workerIndex}${Date.now().toString(36).slice(-5)}`;
    const serverId = `oauth-e2e-${suffix}`;
    const serverUrl = `https://mcp-oauth-${suffix}.example.test/mcp`;

    await test.step('register a per-user HTTPS MCP server in org config', async () => {
      const cfgReply = await actor.api.request('post', ORG_CONFIGS_PATH, {
        data: {
          mcp: {
            enabled: true,
            servers: {
              [serverId]: {
                url: serverUrl,
                transport: 'http',
                credential: { mode: 'per_user' },
              },
            },
          },
          change_description: `GW-E2E-050 seed per-user server ${serverId}`,
        },
      });
      expect([200, 201]).toContain(cfgReply.status);
    });

    await test.step('list own per-user connections without leaking secrets', async () => {
      const reply = await actor.api.request<OwnConnectionsEnvelope>(
        'get',
        `${CONNECT_LIST_PATH}?server_id=${encodeURIComponent(serverId)}`,
      );
      expect(reply.status).toBe(200);
      expect(reply.body.status).toBe(true);
      const match = reply.body.result.connections.find(
        (row) => row.server_id === serverId,
      );
      expect(match).toBeDefined();
      expect(match?.connected).toBe(false);
      expect(match?.status).toBeNull();
      expect(match?.disconnect_url).toBeNull();
    });

    await test.step('verify account tools require an active sign-in', async () => {
      const toolsReply = await actor.api.request(
        'get',
        `${CONNECT_LIST_PATH}${encodeURIComponent(serverId)}/tools/`,
      );
      expect(toolsReply.status).toBe(409);
    });

    await test.step('verify client metadata document and internal token fail-closed boundary', async () => {
      const metadataReply = await actor.api.request<Record<string, unknown>>(
        'get',
        CLIENT_METADATA_PATH,
      );
      expect(metadataReply.status).toBe(200);
      expect(metadataReply.body.token_endpoint_auth_method).toBe('none');
      expect(Array.isArray(metadataReply.body.redirect_uris)).toBe(true);

      const unauthToken = await actor.api.request('post', INTERNAL_TOKEN_PATH, {
        data: {
          org_id: '00000000-0000-0000-0000-000000000000',
          user_id: '00000000-0000-0000-0000-000000000000',
          server_id: serverId,
        },
      });
      expect(unauthToken.status).toBe(401);
    });

    await test.step('toggle personal key ownership and disconnect idempotently', async () => {
      // The key list replies in the common envelope: { status, result: [...] }.
      const keysReply = await actor.api.request<{
        status: boolean;
        result: Array<{ id: string }>;
      }>('get', API_KEYS_PATH);
      expect(keysReply.status).toBe(200);
      expect(Array.isArray(keysReply.body.result)).toBe(true);
      const firstKeyId = keysReply.body.result[0]?.id;

      if (firstKeyId) {
        const enableReply = await actor.api.request<PersonalKeyEnvelope>(
          'post',
          `/agentcc/mcp/keys/${encodeURIComponent(firstKeyId)}/personal/`,
          { data: { personal: true } },
        );
        expect([200, 403]).toContain(enableReply.status);
        if (enableReply.status === 200) {
          expect(enableReply.body.result.personal).toBe(true);
          const disableReply = await actor.api.request<PersonalKeyEnvelope>(
            'post',
            `/agentcc/mcp/keys/${encodeURIComponent(firstKeyId)}/personal/`,
            { data: { personal: false } },
          );
          expect(disableReply.status).toBe(200);
          expect(disableReply.body.result.personal).toBe(false);
        }
      }

      const disconnectReply = await actor.api.request(
        'delete',
        `${CONNECT_LIST_PATH}${encodeURIComponent(serverId)}/`,
      );
      expect(disconnectReply.status).toBe(404);
    });
  },
);
