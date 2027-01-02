import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: verifies the MCP tool revision listing, query validation,
// and missing-revision / baseline decision contracts via actor.api.
const REVISIONS_LIST = '/agentcc/mcp/revisions/';
const APPROVE_BASELINE = '/agentcc/mcp/revisions/approve-baseline/';
const revisionAction = (id: number, action: 'approve' | 'reject') =>
  `/agentcc/mcp/revisions/${id}/${action}/`;

test(
  'GW-E2E-043: MCP tool revision list and pinning endpoints enforce contract and error boundaries',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-043',
      area: 'gateway',
      userGoal:
        'A gateway admin inspects held MCP tool revisions, validates query filters, and receives deterministic 404/200 responses for revision and baseline actions',
      steps: [
        'list MCP tool revisions via /agentcc/mcp/revisions/?status=pending',
        'submit an invalid status filter to /agentcc/mcp/revisions/',
        'attempt to approve and reject a non-existent revision id',
        'submit an approve-baseline request for a server with no pending revisions',
      ],
      backendChecks: [
        'GET /agentcc/mcp/revisions/?status=pending returns HTTP 200 with a revisions array and boolean gateway_synced',
        'GET /agentcc/mcp/revisions/?status=bogus returns HTTP 400',
        'POST /agentcc/mcp/revisions/{unknown}/approve/ and /reject/ return HTTP 404',
        'POST /agentcc/mcp/revisions/approve-baseline/ returns HTTP 200 with an empty approved array when nothing is pending',
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    const serverId = `e2e-rev-srv-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const listed = await actor.api.get<{
      status: boolean;
      result: { revisions: unknown[]; gateway_synced: boolean };
    }>(REVISIONS_LIST, { status: 'pending' });
    expect(listed.status).toBe(true);
    expect(Array.isArray(listed.result.revisions)).toBe(true);
    expect(typeof listed.result.gateway_synced).toBe('boolean');

    const badStatus = await actor.api.request('get', REVISIONS_LIST, {
      params: { status: 'bogus' },
    });
    expect(badStatus.status).toBe(400);

    const missingApprove = await actor.api.request(
      'post',
      revisionAction(999_999_999, 'approve'),
      { data: {} },
    );
    expect(missingApprove.status).toBe(404);

    const missingReject = await actor.api.request(
      'post',
      revisionAction(999_999_999, 'reject'),
      { data: {} },
    );
    expect(missingReject.status).toBe(404);

    const baseline = await actor.api.post<{
      status: boolean;
      result: { server_id: string; approved: unknown[]; gateway_synced: boolean };
    }>(APPROVE_BASELINE, { server_id: serverId });
    expect(baseline.status).toBe(true);
    expect(baseline.result.server_id).toBe(serverId);
    expect(baseline.result.approved).toEqual([]);
  },
);
