import { test, expect } from '@playwright/test';
import { mintedValues } from '../lib/minted-values';
import {
  MAXCHARGE_SERVED, credentialEvidence, credentialRowsQuery, foreignMcpVerdict, gatewayHeaders, l6Plan,
  maxChargeEvidence, mintGatewayActor, parseMcpAnswer, sendMcp, virtualServerBody,
} from '../lib/gateway-journey';

// J03.L6 (HR-JRN-14), offline: the scoped gateway request actor, the MCP answer reader, the credential-use
// reader and the per-profile plan, all over recorded inputs. No stack, no gateway.

const SYNTHETIC_KEY = 'agentcc-test-key-0123456789abcdef'; // synthetic test value

test('gateway actor: mints its own key through the public api-keys route and never serializes it', async () => {
  const posts: Array<{ path: string; body: unknown }> = [];
  const api = { post: async (path: string, body: unknown) => {
    posts.push({ path, body });
    return { result: { key: SYNTHETIC_KEY, gateway_key_id: 'gk-1' } };
  } };
  const actor = await mintGatewayActor({ organizationId: 'org-a', api }, 'j03-l6-a');
  expect(posts).toEqual([{ path: '/agentcc/api-keys/', body: { name: 'j03-l6-a' } }]);
  expect(actor.organizationId).toBe('org-a');
  expect(actor.gatewayKeyId).toBe('gk-1');
  expect(gatewayHeaders(actor).Authorization).toBe(`Bearer ${SYNTHETIC_KEY}`);
  expect(JSON.stringify(actor)).not.toContain(SYNTHETIC_KEY);
  expect(String(actor)).not.toContain(SYNTHETIC_KEY);
  expect(mintedValues()).toContain(SYNTHETIC_KEY);
});

test('gateway actor: a missing key in the answer is a loud, value-free failure', async () => {
  const api = { post: async () => ({ result: {} }) };
  await expect(mintGatewayActor({ organizationId: 'org-a', api }, 'x')).rejects.toThrow(/gateway key/);
});

test('MCP answer: reads a JSON body and the last data frame of an SSE body', () => {
  expect(parseMcpAnswer(200, 'application/json', JSON.stringify({ jsonrpc: '2.0', id: 2,
    result: { tools: [{ name: 'b__echo' }, { name: 'a__echo' }] } }))).toEqual({
    status: 200, names: ['a__echo', 'b__echo'], error: undefined, hasResult: true, listed: true });
  const sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\ndata: {"jsonrpc":"2.0","id":2,"error":{"code":-32600,"message":"virtual server not found"}}\n\n';
  expect(parseMcpAnswer(404, 'text/event-stream', sse)).toEqual({
    status: 404, names: [], error: { code: -32600, message: 'virtual server not found' }, hasResult: false, listed: false });
  expect(parseMcpAnswer(404, 'text/plain', '')).toEqual({ status: 404, names: [], error: undefined, hasResult: false, listed: false });
});

test('MCP answer: a body that is not JSON is read as no result, never thrown over', () => {
  expect(parseMcpAnswer(502, 'text/html', '<html>bad gateway</html>')).toEqual({
    status: 502, names: [], error: undefined, hasResult: false, listed: false });
});

test('foreign verdict: 403, 404 and a JSON-RPC error with no result are refusals', () => {
  const prefix = 'srv-a__';
  for (const answer of [
    parseMcpAnswer(404, 'application/json', JSON.stringify({ error: { code: -32600, message: 'virtual server not found' } })),
    parseMcpAnswer(403, 'application/json', ''),
    parseMcpAnswer(200, 'application/json', JSON.stringify({ jsonrpc: '2.0', id: 3, error: { code: -32602, message: 'unknown tool' } })),
  ]) expect(foreignMcpVerdict(answer, prefix)).toEqual({ refused: true, leaked: [] });
});

test('foreign verdict: any tool of the foreign server, or a result for a call, is a leak', () => {
  const prefix = 'srv-a__';
  const listed = parseMcpAnswer(200, 'application/json', JSON.stringify({ result: { tools: [{ name: 'srv-a__echo' }, { name: 'own__x' }] } }));
  expect(foreignMcpVerdict(listed, prefix)).toEqual({ refused: false, leaked: ['srv-a__echo'] });
  const called = parseMcpAnswer(200, 'application/json', JSON.stringify({ result: { content: [{ type: 'text', text: 'x' }] } }));
  expect(foreignMcpVerdict(called, prefix)).toEqual({ refused: false, leaked: ['<call result>'] });
});

test('foreign verdict: an empty 200 list is neither a refusal nor a leak', () => {
  const empty = parseMcpAnswer(200, 'application/json', JSON.stringify({ result: { tools: [] } }));
  expect(foreignMcpVerdict(empty, 'srv-a__')).toEqual({ refused: false, leaked: [] });
});

test('credential reader: selects only non-secret columns, scoped to one organization', () => {
  const q = credentialRowsQuery('11111111-1111-4111-8111-111111111111');
  expect(q.sql).toContain('FROM agentcc_mcp_credential');
  expect(q.sql).toContain('last_used_at');
  expect(q.sql).not.toMatch(/encrypted_/);
  expect(q.sql).not.toMatch(/\bSELECT\s+\*/i);
  expect(q.sql).toMatch(/ORDER BY/);
  expect(q.params).toEqual(['11111111-1111-4111-8111-111111111111']);
  expect(() => credentialRowsQuery('not-a-uuid')).toThrow(/organization id/);
});

test('credential evidence: identical rows are unchanged; a new row, a use and a status flip are named', () => {
  const row = { id: 'c1', server_id: 's', scope: 'shared', kind: 'bearer', status: 'active', version: 1,
    grant_revision: 0, rotated_at: null, last_used_at: null, deleted: false };
  expect(credentialEvidence([row], [{ ...row }])).toEqual({ unchanged: true, created: [], removed: [], changed: [] });
  expect(credentialEvidence([row], [row, { ...row, id: 'c2' }])).toMatchObject({ unchanged: false, created: ['c2'] });
  expect(credentialEvidence([row], [])).toMatchObject({ unchanged: false, removed: ['c1'] });
  expect(credentialEvidence([row], [{ ...row, last_used_at: '2026-11-21T10:00:00Z' }]))
    .toMatchObject({ unchanged: false, changed: ['c1'] });
  expect(credentialEvidence([row], [{ ...row, status: 'revoked' }])).toMatchObject({ changed: ['c1'] });
});

test('L6 plan: the mcp profile attacks A\'s server and virtual server with B\'s own key; the others take the absence branch', () => {
  const served = l6Plan('mcp', { serverId: 'srv-a', slug: 'vs-a' });
  expect(served.branch).toBe('served');
  expect(served.prefix).toBe('srv-a__');
  const names = served.attempts.map(a => `${a.path} ${a.rpc.method}`);
  expect(names).toEqual(expect.arrayContaining(['/mcp/v/vs-a tools/list', '/mcp/v/vs-a tools/call', '/mcp tools/list', '/mcp tools/call']));
  for (const a of served.attempts) expect(a.actor).toBe('B');
  const call = served.attempts.find(a => a.rpc.method === 'tools/call' && a.path === '/mcp');
  expect(call?.rpc.params).toMatchObject({ name: 'srv-a__echo' });
  const absent = l6Plan('stock', { serverId: 'srv-a', slug: 'vs-a' });
  expect(absent.branch).toBe('absent');
  expect(absent.attempts.every(a => a.expect === 404)).toBe(true);
  expect(absent.attempts.map(a => a.actor).sort()).toEqual(['A', 'A', 'B', 'B']);
  expect(() => l6Plan('mcp', { serverId: '', slug: 'x' })).toThrow(/server id/);
});

test('max-charge: no served-state evidence exists in this tree, so the declaration is false and the gap is named', () => {
  expect(MAXCHARGE_SERVED).toBe(false);
  expect(maxChargeEvidence()).toEqual({ served: false,
    gap: expect.stringMatching(/maxcharge-685.*no (public )?route/is) });
});

function fakeRequest(replies: Array<{ status: number; type: string; body: string; session?: string }>) {
  const seen: Array<{ url: string; headers: Record<string, string>; data: any }> = [];
  const queue = [...replies];
  return { seen, post: async (url: string, init: { headers: Record<string, string>; data: any }) => {
    seen.push({ url, headers: init.headers, data: init.data });
    const next = queue.shift() ?? { status: 500, type: 'text/plain', body: '' };
    return { status: () => next.status, text: async () => next.body,
      headers: () => ({ 'content-type': next.type, ...(next.session ? { 'mcp-session-id': next.session } : {}) }) };
  } };
}

test('sendMcp: initializes, announces, then sends the planned call with the actor\'s own key and the session', async () => {
  const api = { post: async () => ({ result: { key: SYNTHETIC_KEY, gateway_key_id: 'gk-2' } }) };
  const actor = await mintGatewayActor({ organizationId: 'org-b', api }, 'b');
  const req = fakeRequest([
    { status: 200, type: 'application/json', body: '{"jsonrpc":"2.0","id":1,"result":{}}', session: 'sess-1' },
    { status: 202, type: 'text/plain', body: '' },
    { status: 200, type: 'application/json', body: '{"jsonrpc":"2.0","id":2,"error":{"code":-32602,"message":"unknown tool"}}' },
  ]);
  const answer = await sendMcp(req as never, 'http://gw.test', actor, { actor: 'B', path: '/mcp', rpc: { method: 'tools/call', params: { name: 'x__echo' } } });
  expect(req.seen.map(c => c.data.method)).toEqual(['initialize', 'notifications/initialized', 'tools/call']);
  expect(req.seen.every(c => c.url === 'http://gw.test/mcp')).toBe(true);
  expect(req.seen.every(c => c.headers.Authorization === `Bearer ${SYNTHETIC_KEY}`)).toBe(true);
  expect(req.seen[2].headers['Mcp-Session-Id']).toBe('sess-1');
  expect(answer).toMatchObject({ status: 200, error: { code: -32602 }, hasResult: false });
});

test('sendMcp: a refused initialize is the answer; nothing further is sent', async () => {
  const api = { post: async () => ({ result: { key: SYNTHETIC_KEY, gateway_key_id: 'gk-3' } }) };
  const actor = await mintGatewayActor({ organizationId: 'org-b', api }, 'b');
  const req = fakeRequest([{ status: 404, type: 'application/json', body: '{"error":{"code":-32600,"message":"virtual server not found"}}' }]);
  const answer = await sendMcp(req as never, 'http://gw.test', actor, { actor: 'B', path: '/mcp/v/vs', rpc: { method: 'tools/list' } });
  expect(req.seen).toHaveLength(1);
  expect(answer.status).toBe(404);
  expect(answer.error?.message).toBe('virtual server not found');
});

test('virtual server body: the console\'s own patch shape, prefixed naming, one include pattern', () => {
  expect(virtualServerBody('vs-a', 'srv-a')).toEqual({ mcp: { virtual_servers: { 'vs-a': {
    title: 'vs-a', description: null, members: ['srv-a'], naming: 'prefixed',
    tools: { include: ['srv-a/echo'], exclude: null }, access: null } } } });
});
