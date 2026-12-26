import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: verifies the MCP approvals console bridge API contract and
// error boundaries via actor.api without touching browser state.
const APPROVALS_LIST = '/agentcc/mcp/approvals/';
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
      ],
      backendChecks: [
        'GET /agentcc/mcp/approvals/?status=bogus returns HTTP 400 with an invalid-status message',
        'GET /agentcc/mcp/approvals/?status=pending returns HTTP 200 with a result array, HTTP 404 when gateway MCP is disabled, or HTTP 503 when Redis is unavailable',
        'GET /agentcc/mcp/approvals/{unknown}/ returns HTTP 404 or HTTP 503 with a structured message',
        'POST /agentcc/mcp/approvals/{unknown}/decision/ rejects invalid decision payloads with HTTP 400',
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
  },
);
