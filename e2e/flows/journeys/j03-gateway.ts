// J03.L6 body (HR-JRN-14): gateway keys and MCP. Org A seeds a server, a virtual server and a key through the
// product's public paths; org B attacks them with its OWN gateway key; after every attempt the gateway config
// and the credential rows of org A are read again. The credential reader and the plan are in lib/gateway-journey.
// The max-charge step is a product gap (lib/gateway-journey.ts MAXCHARGE_SERVED): this runs everything else.
import type { APIRequestContext, TestInfo } from '@playwright/test';
import { expect } from '@playwright/test';
import type { ScopeActors } from '../../lib/scope-actors';
import type { StateProbe } from '../../lib/state-probe';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { MCP_MOCK } from '../../lib/public-network';
import { gatewayProfile } from '../../lib/profile';
import {
  credentialEvidence, credentialRowsQuery, fingerprint, foreignMcpVerdict, l6Plan, maxChargeEvidence, mintGatewayActor,
  sendMcp, virtualServerBody, type CredentialRow, type GatewayActor,
} from '../../lib/gateway-journey';

const UPDATE_SERVER = '/agentcc/gateways/default/update-mcp-server/';
const UPDATE_CONFIG = '/agentcc/gateways/default/update-config/';
const GATEWAY_CONFIG = '/agentcc/gateways/default/config/';
const MCP_STATUS = '/agentcc/gateways/default/mcp-status/';

type Envelope<T> = { result: T };

export async function runJ03Gateway(testInfo: TestInfo, scopes: ScopeActors, probe: StateProbe, request: APIRequestContext) {
  const A = scopes.ownerA;
  const B = scopes.ownerB;
  const profile = gatewayProfile();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const ids = { serverId: `e2e-j03-${suffix}`, slug: `e2e-j03-vs-${suffix}` };
  const plan = l6Plan(profile, ids);
  const keys: Record<'A' | 'B', GatewayActor> = {
    A: await mintGatewayActor(A, `e2e-j03-l6-a-${suffix}`),
    B: await mintGatewayActor(B, `e2e-j03-l6-b-${suffix}`),
  };
  const rows = async (org: string) => probe.pg<CredentialRow>(credentialRowsQuery(org).sql, credentialRowsQuery(org).params);
  const baseline = { A: await rows(A.organizationId), B: await rows(B.organizationId) };

  let configFingerprint = async () => '';
  if (plan.branch === 'served') {
    await A.api.post(UPDATE_SERVER, { server_id: ids.serverId,
      config: { transport: 'http', url: MCP_MOCK.url, auth: { type: 'bearer', token: MCP_MOCK.bearer } } });
    await A.api.post(UPDATE_CONFIG, { mcp: { enabled: true, access: { default: 'allow' } } });
    await A.api.post(UPDATE_CONFIG, virtualServerBody(ids.slug, ids.serverId));
    // Positive control: A's own key reaches its own virtual server before B tries anything.
    await expect.poll(async () => (await sendMcp(request, E2E.gatewayUrl, keys.A,
      { path: `/mcp/v/${ids.slug}`, rpc: { method: 'tools/list' } })).names, POLL.GATEWAY_SYNC).toEqual([`${plan.prefix}echo`]);
    configFingerprint = async () => fingerprint((await A.api.get<Envelope<{ mcp?: unknown }>>(GATEWAY_CONFIG)).result.mcp);
  } else {
    // MCP is off for every org: the console says so for both, and no MCP route answers.
    for (const org of [A, B]) {
      const status = await org.api.get<Envelope<{ enabled: boolean }>>(MCP_STATUS);
      expect.soft(status.result.enabled, 'L6 MCP disabled in the profile').toBe(false);
    }
  }
  const before = await configFingerprint();

  for (const [index, attempt] of plan.attempts.entries()) {
    const answer = await sendMcp(request, E2E.gatewayUrl, keys[attempt.actor], attempt);
    const afterRows = { A: await rows(A.organizationId), B: await rows(B.organizationId) };
    const evidence = { A: credentialEvidence(baseline.A, afterRows.A), B: credentialEvidence(baseline.B, afterRows.B) };
    const unchanged = (await configFingerprint()) === before;
    if (plan.branch === 'served') {
      const verdict = foreignMcpVerdict(answer, plan.prefix);
      expect.soft(verdict.leaked, `L6 attempt ${index}: nothing of A's server reaches B`).toEqual([]);
      expect.soft(answer.status === 403 || answer.status === 404 || verdict.refused || answer.names.length === 0,
        `L6 attempt ${index}: B's call on A's ids is refused or sees no tool`).toBe(true);
    } else {
      expect.soft(answer.status, `L6 absent route ${attempt.path} for ${attempt.actor}`).toBe(attempt.expect);
    }
    expect.soft(unchanged, `L6 attempt ${index}: A's gateway config unchanged`).toBe(true);
    expect.soft(evidence.A.unchanged, `L6 attempt ${index}: A's credential rows unchanged (no foreign credential use)`).toBe(true);
    expect.soft(evidence.B.created, `L6 attempt ${index}: no MCP credential created for B`).toEqual([]);
    await testInfo.attach(`j03-l6-attempt-${index}`, { contentType: 'application/json', body: JSON.stringify({
      actor: attempt.actor, path: attempt.path, method: attempt.rpc.method, status: answer.status,
      toolCount: answer.names.length, configUnchanged: unchanged, credentials: { A: evidence.A, B: evidence.B } }) });
  }
  await testInfo.attach('j03-l6-max-charge', { contentType: 'application/json', body: JSON.stringify(maxChargeEvidence()) });
  expect(testInfo.errors.length, 'L6 executed assertions').toBe(0);
}
