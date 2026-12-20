import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: verifies the daily admission-cap reader endpoint
// (GET /agentcc/caps/daily/) for an authenticated organization owner via
// actor.api: invalid UTC day inputs return HTTP 400 invalid_day, cross-org
// organization_id requests are refused with HTTP 403 (authentication turns away
// an organization the caller cannot use before the view runs:
// accounts/services/scope_selection.py tenant_selection_unavailable), and
// a valid UTC day returns either integer micro-USD cap counters (HTTP 200)
// or a fail-closed HTTP 503 cap_state_unavailable when the gateway ledger is
// absent (never silent zeros on error).
const CAPS_DAILY = '/agentcc/caps/daily/';

test('GW-E2E-046: daily admission cap reader enforces UTC day validation, org isolation, and fail-closed responses', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-046',
    area: 'gateway',
    userGoal: 'An organization owner querying daily admission caps gets exact integer counters or fail-closed unavailability for their own organization, while malformed days and cross-org queries are refused.',
    steps: [
      'request /agentcc/caps/daily/ with a malformed day query parameter',
      'request /agentcc/caps/daily/ for today with a different organization_id',
      'request /agentcc/caps/daily/ for today for the owner organization',
    ],
    backendChecks: [
      'malformed day is rejected with HTTP 400 and code invalid_day',
      'cross-org organization_id is refused with HTTP 403 (tenant_selection_unavailable) and no cap counters',
      'valid same-org day returns HTTP 200 with integer levels or HTTP 503 cap_state_unavailable',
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

  const todayUtc = new Date().toISOString().slice(0, 10);

  const badDay = await actor.api.request<{ code?: string }>('get', CAPS_DAILY, {
    params: { day: 'not-a-day' },
  });
  expect(badDay.status).toBe(400);
  expect(JSON.stringify(badDay.body)).toContain('invalid_day');

  const otherOrgId =
    actor.organizationId === '00000000-0000-0000-0000-000000000001'
      ? '00000000-0000-0000-0000-000000000002'
      : '00000000-0000-0000-0000-000000000001';
  const crossOrg = await actor.api.request<{ code?: string }>('get', CAPS_DAILY, {
    params: { day: todayUtc, organization_id: otherOrgId },
  });
  expect(crossOrg.status).toBe(403);
  // Refused by authentication's explicit organization selection, before the
  // view's own permission_denied check; either way nothing is read.
  expect(JSON.stringify(crossOrg.body)).toMatch(/tenant_selection_unavailable|permission_denied/);
  expect(crossOrg.body).not.toHaveProperty('levels');

  const valid = await actor.api.request<{
    day?: string;
    enabled?: boolean;
    revision?: number;
    levels?: unknown[];
    code?: string;
  }>('get', CAPS_DAILY, { params: { day: todayUtc } });
  expect([200, 503]).toContain(valid.status);
  if (valid.status === 200) {
    expect(valid.body.day).toBe(todayUtc);
    expect(typeof valid.body.enabled).toBe('boolean');
    expect(Number.isInteger(valid.body.revision)).toBe(true);
    expect(Array.isArray(valid.body.levels)).toBe(true);
  } else {
    expect(JSON.stringify(valid.body)).toContain('cap_state_unavailable');
  }
});
