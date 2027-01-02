import assert from 'node:assert/strict';

export interface McpCredentials { apiKey: string; secretKey: string; workspaceId: string }
export interface McpToolResult {
  isError?: boolean; content: { type: string; text?: string }[]; structuredContent: unknown;
}
export interface McpTool { name: string; description?: string; inputSchema: unknown }
export interface McpToolError { code: string; message: string; details?: unknown }
export interface McpSession {
  protocolVersion: string;
  listTools(): Promise<McpTool[]>;
  callTool<T>(name: string, args: unknown): Promise<T>;
  callToolError(name: string, args: unknown): Promise<McpToolError>;
}

// tfc/asgi.py serves /mcp as stateless streamable HTTP with JSON responses (mcp_app.py).
export const MCP_PROTOCOL_VERSION = '2025-03-26';
const LIST_PAGES = 20;
// mcp_server/catalog/surface.yaml, hidden: tools that tools/list and search_tools leave out; a call by name works.
export const UNLISTED_TOOLS = [
  'get_workspace', 'get_knowledge_base', 'get_annotation_queue', 'list_gateway_session_requests',
  'list_agent_version_code_changes', 'get_environment_readiness_for_scenarios', 'unlock_environment_version',
  'preview_skill_release_request', 'submit_skill_release_request',
];

export class McpHttpError extends Error {
  constructor(readonly method: string, readonly status: number, readonly body: string) {
    super(`MCP ${method} HTTP ${status}: ${body.slice(0, 300)}`);
  }
}

function mcpOrigin(apiUrl: string): string {
  const url = new URL(apiUrl);
  assert.equal(url.hostname, 'localhost', 'MCP client sends keys to localhost only');
  assert.equal(url.protocol, 'http:');
  assert.equal(url.username + url.password + url.search + url.hash, '');
  assert.equal(url.pathname, '/');
  return url.origin;
}

function toolPayload(result: McpToolResult): unknown {
  const payload = JSON.parse(result.content.filter(item => item.type === 'text').map(item => item.text).join(''));
  // mcp_app.py emits the same executor-unwrapped object in both representations.
  assert.deepEqual(result.structuredContent, payload, 'MCP structured/text disagreement');
  return payload;
}

export function parseToolResult<T>(result: McpToolResult): T {
  assert.notEqual(result.isError, true, 'MCP returned a tool error');
  const payload = toolPayload(result) as { _mcp?: { truncated?: boolean } };
  assert.notEqual(payload._mcp?.truncated, true, 'MCP payload was truncated');
  return payload as T;
}

// mcp_app.py:_error_result shapes every tool failure as { error: { code, message, details? } }.
export function parseToolError(result: McpToolResult): McpToolError {
  assert.equal(result.isError, true, 'MCP tool call was expected to fail');
  const payload = toolPayload(result) as { error?: McpToolError };
  assert.ok(payload.error, 'MCP tool error has no error object');
  return payload.error;
}

export async function mcpSession(apiUrl: string, credentials: McpCredentials,
  options: { signal?: AbortSignal; clientName?: string; toolsets?: string; readOnly?: boolean } = {}): Promise<McpSession> {
  // mcp_server/surface.py: the URL chooses which tools tools/list names. Every tool can be called either way.
  const query = new URLSearchParams();
  if (options.toolsets) query.set('toolsets', options.toolsets);
  if (options.readOnly) query.set('read_only', 'true');
  const endpoint = `${mcpOrigin(apiUrl)}/mcp${query.size ? `?${query}` : ''}`;
  let id = 0;
  let protocolVersion = MCP_PROTOCOL_VERSION;
  const headers = () => ({ 'X-Api-Key': credentials.apiKey, 'X-Secret-Key': credentials.secretKey,
    'X-Workspace-Id': credentials.workspaceId, 'Content-Type': 'application/json',
    Accept: 'application/json, text/event-stream', 'MCP-Protocol-Version': protocolVersion });
  const post = (body: unknown) => fetch(endpoint, { method: 'POST', headers: headers(),
    signal: options.signal ?? AbortSignal.timeout(60_000), redirect: 'error', body: JSON.stringify(body) });
  async function rpc<T>(method: string, params: unknown): Promise<T> {
    const response = await post({ jsonrpc: '2.0', id: ++id, method, params });
    if (response.status !== 200) throw new McpHttpError(method, response.status, await response.text());
    const message = await response.json();
    assert.equal(message.error, undefined, `MCP ${method} protocol error`);
    return message.result as T;
  }

  const init = await rpc<{ protocolVersion: string }>('initialize', { protocolVersion, capabilities: {},
    clientInfo: { name: options.clientName ?? 'futureagi-e2e', version: '1.0.0' } });
  protocolVersion = init.protocolVersion;
  const notification = await post({ jsonrpc: '2.0', method: 'notifications/initialized' });
  if (notification.status !== 202) {
    throw new McpHttpError('notifications/initialized', notification.status, await notification.text());
  }

  return {
    protocolVersion,
    async listTools() {
      const tools: McpTool[] = [];
      let cursor: string | undefined;
      for (let page = 0; page < LIST_PAGES; page++) {
        const result = await rpc<{ tools: McpTool[]; nextCursor?: string }>('tools/list', cursor ? { cursor } : {});
        tools.push(...result.tools);
        cursor = result.nextCursor;
        if (!cursor) return tools;
      }
      throw new Error('MCP tools/list did not terminate');
    },
    async callTool<T>(name: string, args: unknown) {
      return parseToolResult<T>(await rpc<McpToolResult>('tools/call', { name, arguments: args }));
    },
    async callToolError(name: string, args: unknown) {
      return parseToolError(await rpc<McpToolResult>('tools/call', { name, arguments: args }));
    },
  };
}
