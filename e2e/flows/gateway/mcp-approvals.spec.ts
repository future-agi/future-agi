import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: verifies the MCP approvals console bridge API contract and
// error boundaries via actor.api without touching browser state.
const APPROVALS_LIST = '/agentcc/mcp/approvals/';
const MCP_STATUS = '/agentcc/gateways/default/mcp-status/';
const UPDATE_CONFIG = '/agentcc/gateways/default/update-config/';
const approvalDetail = (id: string) =>
  `/agentcc/mcp/approvals/${encodeURIComponent(id)}/`;
const approvalDecision = (id: string) =>
  `/agentcc/mcp/approvals/${encodeURIComponent(id)}/decision/`;

test(
  'GW-E2E-042: MCP approvals bridge validates filters and enforces decision boundaries',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-042',
      area: 'gateway',
      userGoal:
        'A gateway admin queries MCP tool approvals and receives deterministic filter validation and missing/unavailable handling',
      steps: [
        'query /agentcc/mcp/approvals/ with an invalid status filter',
        'query /agentcc/mcp/approvals/ with a valid pending status filter',
        'fetch an unknown approval id via /agentcc/mcp/approvals/{approval_id}/',
        'submit a malformed decision payload to /agentcc/mcp/approvals/{approval_id}/decision/',
        'read /agentcc/gateways/default/mcp-status/ and, when the gateway has no store for approvals, try to switch an approval rule on',
      ],
      backendChecks: [
        'GET /agentcc/mcp/approvals/?status=bogus returns HTTP 400 with an invalid-status message',
        'GET /agentcc/mcp/approvals/?status=pending returns HTTP 200 with a result array, HTTP 404 when gateway MCP is disabled, or HTTP 503 when Redis is unavailable',
        'GET /agentcc/mcp/approvals/{unknown}/ returns HTTP 404 or HTTP 503 with a structured message',
        'POST /agentcc/mcp/approvals/{unknown}/decision/ rejects invalid decision payloads with HTTP 400',
        'On a gateway without a store for approvals, POST /agentcc/gateways/default/update-config/ with an approval rule returns HTTP 409 approval_store_missing, and the approvals list names a Redis of its own',
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    const unknownId = `e2e-missing-approval-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const invalidStatus = await actor.api.request<{ message?: string }>(
      'get',
      APPROVALS_LIST,
      { params: { status: 'bogus' } },
    );
    expect(invalidStatus.status).toBe(400);
    expect(invalidStatus.body.message).toContain('Invalid approval status');

    const pending = await actor.api.request<{
      result?: unknown[];
      message?: string;
    }>('get', APPROVALS_LIST, { params: { status: 'pending' } });
    expect([200, 404, 503]).toContain(pending.status);
    if (pending.status === 200) {
      expect(Array.isArray(pending.body.result)).toBe(true);
    } else {
      expect(typeof pending.body.message).toBe('string');
    }

    const detail = await actor.api.request<{ message?: string }>(
      'get',
      approvalDetail(unknownId),
    );
    expect([404, 503]).toContain(detail.status);
    expect(typeof detail.body.message).toBe('string');

    const badDecision = await actor.api.request('post', approvalDecision(unknownId), {
      data: { decision: 'invalid_action' },
    });
    expect(badDecision.status).toBe(400);

    const status = await actor.api.request<{
      result?: { features?: { approval_store?: boolean } };
    }>('get', MCP_STATUS);
    expect(status.status).toBe(200);
    // Nobody could ever approve a call there, so the rule is not saved. A stack
    // whose gateway has a store is left alone: it takes the rule as before.
    if (status.body.result?.features?.approval_store === false) {
      const switchOn = await actor.api.request<{
        code?: string;
        message?: string;
      }>('post', UPDATE_CONFIG, {
        data: {
          mcp: {
            virtual_servers: {
              'e2e-approvals': {
                members: ['docs'],
                approval: { require: 'write' },
              },
            },
          },
        },
      });
      expect(switchOn.status).toBe(409);
      expect(switchOn.body.code).toBe('approval_store_missing');
      if (pending.status === 503) {
        expect(pending.body.message).toContain('a Redis of its own');
      }
    }
  },
);
