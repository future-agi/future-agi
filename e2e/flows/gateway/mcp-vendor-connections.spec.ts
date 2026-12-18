import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const BINDINGS_PATH = '/agentcc/mcp/vendor-bindings/';
const CONNECTIONS_PATH = '/agentcc/mcp/vendor-connections/';
const INTERNAL_CREDENTIAL_PATH = '/agentcc/mcp/vendors/internal/credential/';

test('GW-E2E-053: MCP partner vendor routes stay hidden when disabled by default and internal credential refuses unauthenticated callers', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-053',
    area: 'gateway',
    userGoal: 'Opt-in MCP partner vendor connection routes remain gated off by default (HTTP 404) and the gateway-only internal credential route refuses callers without the internal secret.',
    steps: [
      'post a vendor binding creation request on the default-disabled stack',
      'list vendor connections on the default-disabled stack',
      'post to the internal vendor credential route without the internal gateway secret',
    ],
    backendChecks: [
      'Vendor binding and connection routes return HTTP 404 while AGENTCC_MCP_VENDORS_ENABLED is off.',
      'Internal vendor credential route refuses unauthenticated callers with HTTP 401 and no token fields.',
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

  await test.step('hide POST /agentcc/mcp/vendor-bindings/ with 404 when disabled', async () => {
    const reply = await actor.api.request('post', BINDINGS_PATH, { data: {} });
    expect(reply.status).toBe(404);
  });

  await test.step('hide GET /agentcc/mcp/vendor-connections/ with 404 when disabled', async () => {
    const reply = await actor.api.request('get', CONNECTIONS_PATH);
    expect(reply.status).toBe(404);
  });

  await test.step('refuse internal vendor credential lookup without X-Agentcc-MCP-Internal secret', async () => {
    const reply = await actor.api.request<{ error?: string }>('post', INTERNAL_CREDENTIAL_PATH, {
      data: {
        org_id: actor.organizationId,
        server_id: 'slack-vendor',
        vendor: 'pipedream',
        end_user: { source: 'member', id: actor.organizationId },
      },
    });
    expect(reply.status).toBe(401);
    expect(reply.body?.error).toBe('unauthorized');
    expect(JSON.stringify(reply.body)).not.toContain('access_token');
  });
});
