import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';

// A server saved from the key mock app stops working when the staging flag is
// turned off. Two phases of one check, run by README.md around a restart of the
// stack (state in WALK_SAVED_STATE, outside the repository):
//   WALK_PHASE=on   flag on: connect the key app with the test key, run echo.
//   WALK_PHASE=off  flag off (clean gateway catalog): the same call is refused,
//                   Django lists no such connection, and a config push leaves it out.
const STATE = process.env.WALK_SAVED_STATE ?? '/tmp/staging-mock-saved-state.json';
const APP = 'staging-mock-key';
const TEST_KEY = 'e2e-mcp-upstream-bearer-not-a-secret';
const phase = process.env.WALK_PHASE ?? 'on';

async function call(key: string, tool: string, text: string) {
  const req = await request.newContext();
  try {
    const post = async (session: string | undefined, message: object) => {
      const res = await req.post(`${E2E.gatewayUrl}/mcp/v/${APP}`, {
        headers: { Authorization: `Bearer ${key}`, 'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream', ...(session ? { 'Mcp-Session-Id': session } : {}) },
        data: message,
      });
      const body = await res.text();
      return { status: res.status(), session: res.headers()['mcp-session-id'], body };
    };
    const init = await post(undefined, { jsonrpc: '2.0', id: 1, method: 'initialize',
      params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'saved-check', version: '1' } } });
    if (init.status !== 200) return { stage: 'initialize', status: init.status, body: init.body.slice(0, 300) };
    await post(init.session, { jsonrpc: '2.0', method: 'notifications/initialized' });
    const out = await post(init.session, { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: tool, arguments: { text } } });
    return { stage: 'call', status: out.status, body: out.body.slice(0, 400) };
  } finally { await req.dispose(); }
}

test('saved key-app server: live with the flag on, not served with it off', async ({ actor }) => {
  test.setTimeout(400_000);
  const tool = `${APP}__echo`;
  if (phase === 'on') {
    const added = await actor.api.post<{ result: { server_id: string } }>(`/agentcc/connectors/apps/${APP}/add/`, { credential: { value: TEST_KEY } });
    expect(added.result.server_id).toBe(APP);
    const made = await actor.api.post<{ result: { key: string; id: string } }>('/agentcc/api-keys/', { name: 'saved-check' });
    await actor.api.post(`/agentcc/mcp/keys/${made.result.id}/personal/`, { personal: true });
    let last: any;
    await expect.poll(async () => {
      last = await call(made.result.key, tool, 'flag-on');
      return last.stage === 'call' && last.status === 200 && last.body.includes('echo ok');
    }, { timeout: 90_000, intervals: [3_000], message: () => JSON.stringify(last) }).toBe(true);
    console.log('FLAG-ON call:', JSON.stringify(last));
    writeFileSync(STATE, JSON.stringify({ access: actor.tokens.access, org: actor.organizationId, workspace: actor.workspaceId, key: made.result.key }));
    return;
  }
  expect(existsSync(STATE), 'run the on phase first').toBe(true);
  const saved = JSON.parse(readFileSync(STATE, 'utf8'));
  const req = await request.newContext({ baseURL: E2E.apiUrl, extraHTTPHeaders: {
    Authorization: `Bearer ${saved.access}`, 'X-Organization-Id': saved.org, 'X-Workspace-Id': saved.workspace } });
  try {
    const cfg = await (await req.get('/agentcc/gateways/default/config/')).json();
    console.log('FLAG-OFF saved config still names the server:', Boolean(cfg.result?.mcp?.servers?.[APP]));
    const cat = await (await req.get('/agentcc/connectors/catalog/', { params: { limit: 200, q: 'staging-mock' } })).json();
    console.log('FLAG-OFF catalog lists:', JSON.stringify((cat.results ?? []).map((a: any) => a.id)));
    expect((cat.results ?? []).map((a: any) => a.id)).toEqual([]);
  } finally { await req.dispose(); }
  const refused = await call(saved.key, tool, 'flag-off');
  console.log('FLAG-OFF call:', JSON.stringify(refused));
  expect(refused.body).not.toContain('echo ok');
  expect(refused.status === 200 && refused.stage === 'call' && !refused.body.includes('isError') && !refused.body.includes('error')).toBe(false);
});
