import { test, expect } from '../lib/fixtures';
import { E2E } from '../lib/env';
import { MCP_PROTOCOL_VERSION, McpHttpError, UNLISTED_TOOLS, mcpSession } from '../lib/mcp-client';

// futureagi/mcp_server/views/transport.py:MCPToolListView, the same registry and enabled-tools filter.
const INTERNAL_TOOLS = '/mcp/internal/tools/';

interface InternalTools { result: { tools: { name: string }[] } }
interface UserInfo { organization: { id: string } }

test('MCP client: initialize, tools/list and tools/call reach the backend /mcp endpoint with the org key pair',
  async ({ actor }, testInfo) => {
    const session = await mcpSession(E2E.apiUrl, actor, { toolsets: 'all' });
    expect(session.protocolVersion).toBe(MCP_PROTOCOL_VERSION);

    const listed = (await session.listTools()).map(tool => tool.name).sort();
    const internal = await actor.api.get<InternalTools>(INTERNAL_TOOLS);
    await testInfo.attach('mcp-tools', { contentType: 'application/json',
      body: JSON.stringify({ organizationId: actor.organizationId, count: listed.length, tools: listed }) });
    expect(listed).toEqual(internal.result.tools.map(tool => tool.name)
      .filter(name => !UNLISTED_TOOLS.includes(name)).sort());
    expect(listed).toContain('whoami');

    const whoami = await session.callTool<UserInfo>('whoami', {});
    expect(whoami.organization.id).toBe(actor.organizationId);
  });

test('MCP client: an unknown tool is a tool error result, not a protocol error', async ({ actor }) => {
  const session = await mcpSession(E2E.apiUrl, actor);
  const name = `e2e-no-such-tool-${Date.now().toString(36)}`;
  const error = await session.callToolError(name, {});
  expect(error).toMatchObject({ code: 'NOT_FOUND', message: expect.stringContaining(`Tool not found: ${name}.`) });
});

test('MCP client: the endpoint answers 401 without keys and with a wrong secret', async ({ actor }) => {
  const refused = async (credentials: { apiKey: string; secretKey: string }) => {
    try {
      await mcpSession(E2E.apiUrl, { ...credentials, workspaceId: actor.workspaceId });
    } catch (error) {
      return error;
    }
    throw new Error('MCP session opened without valid keys');
  };

  const missing = await refused({ apiKey: '', secretKey: '' });
  expect(missing).toBeInstanceOf(McpHttpError);
  expect((missing as McpHttpError).status).toBe(401);
  expect(JSON.parse((missing as McpHttpError).body).error_description).toBe('Authentication required');

  const wrong = await refused({ apiKey: actor.apiKey, secretKey: `${actor.secretKey}-wrong` });
  expect(wrong).toBeInstanceOf(McpHttpError);
  expect((wrong as McpHttpError).status).toBe(401);
  expect(JSON.parse((wrong as McpHttpError).body).error_description).toBe('Invalid credentials');
});
