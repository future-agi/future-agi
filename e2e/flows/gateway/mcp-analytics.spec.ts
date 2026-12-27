import { newBackendRequest } from '../../lib/backend-request';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { provisionActor } from '../../lib/provisioning';

const LOGS_WEBHOOK_PATH = '/agentcc/webhook/logs/';
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || 'e2e-agentcc-webhook-secret';
const ORG_ANALYTICS_PATH = '/agentcc/mcp/analytics/';
const gwAnalyticsPath = (gatewayId: string) =>
  `/agentcc/gateways/${encodeURIComponent(gatewayId)}/mcp-analytics/`;

interface McpAnalyticsSummary {
  total_calls: number;
  guardrail_blocks: number;
  errors: number;
  p50_latency_ms: number;
  p95_latency_ms: number;
  estimated_spend_usd: number;
  byo_calls: number;
  managed_oauth_calls: number;
}

interface McpAnalyticsBucket {
  ts: string | null;
  total_calls: number;
}

interface McpAnalyticsPayload {
  source: string;
  range: string;
  scope: string;
  gateway_id?: string;
  summary: McpAnalyticsSummary;
  buckets: McpAnalyticsBucket[];
  top_clients: { client_id: string; calls: number; p95_latency_ms: number }[];
  recent_calls: { id: number; status: string; decision: string }[];
}

test(
  'GW-E2E-030: gateway MCP tool-call webhook records populate org and per-gateway analytics with p95 and scope isolation',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-030',
      area: 'gateway',
      userGoal:
        'A platform engineer inspects org-wide and per-gateway MCP analytics after tool calls are ingested from the gateway webhook',
      steps: [
        'mint an organization gateway API key',
        'deliver MCP tool_call records across default, physical gateway, and virtual server dimensions via /agentcc/webhook/logs/',
        're-deliver the same batch to verify idempotent deduplication in agentcc_tool_call',
        'query /agentcc/mcp/analytics/ across ranges and scopes and /agentcc/gateways/{gateway_id}/mcp-analytics/',
        'query the same analytics routes from an isolated peer organization',
      ],
      backendChecks: [
        'agentcc_tool_call stores one row per unique event_id under the delivering org',
        'GET /agentcc/mcp/analytics/ returns matching total_calls, guardrail_blocks, errors, p95_latency_ms, spend, and bucket totals',
        'scope=personal and scope=workspace partition BYOK and managed calls accurately',
        'GET /agentcc/gateways/{gateway_id}/mcp-analytics/ isolates physical gateway and default gateway traffic',
        'peer organizations never observe the caller organization tool calls',
      ],
    }),
  },
  async ({ probe }, testInfo) => {
    test.setTimeout(180_000);
    const req = await newBackendRequest();
    const accounts = await newBackendRequest({ baseURL: E2E.apiUrl });
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const caller = await provisionActor(accounts, `gw-mcp-${suffix}`);
    const peer = await provisionActor(accounts, `gw-mcp-peer-${suffix}`);

    const createdKey = await caller.api.post<{
      result: { gateway_key_id: string };
    }>('/agentcc/api-keys/', { name: `e2e-mcp-analytics-${suffix}` });
    const gatewayKeyId = createdKey.result.gateway_key_id;
    const physicalGwId = `gw-phys-${suffix}`;
    const nowIso = new Date().toISOString();

    const webhookBatch = [
      {
        v: 1,
        kind: 'tool_call',
        event_id: `mcp-e2e-${suffix}-1`,
        tool_call_id: `mcp-e2e-${suffix}-1`,
        org_id: caller.organizationId,
        started_at: nowIso,
        server_id: 'slack',
        tool: 'post_message',
        outcome: 'success',
        is_error: false,
        latency_ms: 40,
        api_key_id: gatewayKeyId,
        user_id: '',
        client_id: 'cursor',
        billing_mode: 'byok',
        credential_type: 'oauth2',
        credential_source: 'personal',
        billed_cost_micros: 50_000,
      },
      {
        v: 1,
        kind: 'tool_call',
        event_id: `mcp-e2e-${suffix}-2`,
        tool_call_id: `mcp-e2e-${suffix}-2`,
        org_id: caller.organizationId,
        started_at: nowIso,
        server_id: 'github',
        tool: 'create_issue',
        outcome: 'denied',
        denied_by: 'policy',
        error_code: 'tool_call_blocked',
        is_error: false,
        latency_ms: 190,
        api_key_id: gatewayKeyId,
        client_id: 'desktop-mcp',
        billing_mode: 'managed',
        credential_type: 'managed_oauth',
        credential_source: 'workspace',
        billed_cost_micros: 250_000,
      },
      {
        v: 1,
        kind: 'tool_call',
        event_id: `mcp-e2e-${suffix}-3`,
        tool_call_id: `mcp-e2e-${suffix}-3`,
        org_id: caller.organizationId,
        started_at: nowIso,
        server_id: 'linear',
        tool: 'list_issues',
        outcome: 'success',
        is_error: false,
        latency_ms: 120,
        api_key_id: gatewayKeyId,
        gateway_id: physicalGwId,
        client_id: 'cursor',
        billing_mode: 'byok',
        credential_type: 'oauth2',
        credential_source: 'personal',
        billed_cost_micros: 25_000,
      },
      {
        v: 1,
        kind: 'tool_call',
        event_id: `mcp-e2e-${suffix}-4`,
        tool_call_id: `mcp-e2e-${suffix}-4`,
        org_id: caller.organizationId,
        started_at: nowIso,
        server_id: 'slack',
        tool: 'delete_channel',
        outcome: 'denied',
        denied_by: 'policy',
        error_code: 'tool_denied',
        is_error: false,
        latency_ms: 120,
        api_key_id: gatewayKeyId,
        client_id: 'cursor',
        billing_mode: 'byok',
        credential_type: 'oauth2',
        credential_source: 'personal',
        billed_cost_micros: 0,
      },
    ];

    await test.step('deliver webhook batch and verify idempotent replay', async () => {
      const first = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
        headers: { 'X-Webhook-Secret': WEBHOOK_SECRET },
        data: { logs: webhookBatch },
      });
      expect(first.status(), await first.text()).toBe(200);
      const firstJson = (await first.json()) as { result: { ingested: number } };
      expect(firstJson.result.ingested).toBe(4);

      const replay = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
        headers: { 'X-Webhook-Secret': WEBHOOK_SECRET },
        data: { logs: webhookBatch },
      });
      expect(replay.status(), await replay.text()).toBe(200);
      const replayJson = (await replay.json()) as {
        result: { ingested: number };
      };
      expect(replayJson.result.ingested).toBe(0);

      const rows = await probe.pg<{ cnt: string }>(
        'SELECT count(*) AS cnt FROM agentcc_tool_call WHERE organization_id = $1',
        [caller.organizationId],
      );
      expect(Number(rows[0].cnt)).toBe(4);
    });

    await test.step('verify org-wide, scoped, and per-gateway analytics', async () => {
      const orgWide = await caller.api.get<McpAnalyticsPayload>(
        ORG_ANALYTICS_PATH,
        { range: '7d', scope: 'all' },
      );
      expect(orgWide.source).toBe('live');
      expect(orgWide.summary.total_calls).toBe(4);
      expect(orgWide.summary.guardrail_blocks).toBe(1);
      expect(orgWide.summary.errors).toBe(1);
      expect(orgWide.summary.p50_latency_ms).toBe(120);
      expect(orgWide.summary.p95_latency_ms).toBe(190);
      expect(orgWide.summary.byo_calls).toBe(3);
      expect(orgWide.summary.managed_oauth_calls).toBe(1);
      expect(orgWide.summary.estimated_spend_usd).toBeCloseTo(0.325, 6);
      expect(
        orgWide.buckets.reduce((acc, b) => acc + b.total_calls, 0),
      ).toBe(4);
      expect(orgWide.recent_calls.map((call) => call.status).sort()).toEqual([
        'blocked',
        'denied',
        'ok',
        'ok',
      ]);

      const h24 = await caller.api.get<McpAnalyticsPayload>(ORG_ANALYTICS_PATH, {
        range: '24h',
      });
      expect(h24.buckets.length).toBe(24);
      expect(h24.buckets.reduce((acc, b) => acc + b.total_calls, 0)).toBe(4);

      const personal = await caller.api.get<McpAnalyticsPayload>(
        ORG_ANALYTICS_PATH,
        { range: '7d', scope: 'personal' },
      );
      expect(personal.summary.total_calls).toBe(3);

      const workspace = await caller.api.get<McpAnalyticsPayload>(
        ORG_ANALYTICS_PATH,
        { range: '7d', scope: 'workspace' },
      );
      expect(workspace.summary.total_calls).toBe(1);

      const defaultGw = await caller.api.get<McpAnalyticsPayload>(
        gwAnalyticsPath('default'),
        { range: '7d' },
      );
      expect(defaultGw.gateway_id).toBe('default');
      expect(defaultGw.summary.total_calls).toBe(3);

      const physicalGw = await caller.api.get<McpAnalyticsPayload>(
        gwAnalyticsPath(physicalGwId),
        { range: '7d' },
      );
      expect(physicalGw.gateway_id).toBe(physicalGwId);
      expect(physicalGw.summary.total_calls).toBe(1);
      expect(physicalGw.summary.p95_latency_ms).toBe(120);
    });

    await test.step('verify peer org isolation', async () => {
      const peerOrgWide = await peer.api.get<McpAnalyticsPayload>(
        ORG_ANALYTICS_PATH,
        { range: '7d' },
      );
      expect(peerOrgWide.summary.total_calls).toBe(0);
      expect(peerOrgWide.buckets).toEqual([]);

      const peerGw = await peer.api.get<McpAnalyticsPayload>(
        gwAnalyticsPath(physicalGwId),
        { range: '7d' },
      );
      expect(peerGw.summary.total_calls).toBe(0);
    });

    await accounts.dispose();
    await req.dispose();
  },
);
