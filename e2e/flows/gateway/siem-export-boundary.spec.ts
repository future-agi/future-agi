import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: verifies the SIEM export API boundary for an authenticated org
// owner via actor.api. When the deployment switch AGENTCC_SIEM_EXPORT_ENABLED
// is off (the default on the standard E2E stack), every SIEM route returns 404
// with no secret or configuration payload; when enabled, the owner can list
// destinations and invalid SSRF/non-HTTPS URLs are refused with 400.
const SIEM_DESTINATIONS = '/agentcc/siem/destinations/';
const SIEM_DELIVERIES = '/agentcc/siem/deliveries/';

test('GW-E2E-045: SIEM export routes enforce the deployment switch and refuse unsafe destination URLs', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-045',
    area: 'gateway',
    userGoal: 'An organization owner sees SIEM export routes hidden while the deployment switch is off, or guarded against non-HTTPS and loopback SSRF URLs when enabled.',
    steps: [
      'read the SIEM destinations endpoint as the organization owner',
      'read the SIEM deliveries endpoint as the organization owner',
      'when SIEM export is enabled on the stack, attempt to register a loopback HTTP destination URL',
    ],
    backendChecks: [
      'with AGENTCC_SIEM_EXPORT_ENABLED off, both routes return HTTP 404 without exposing destination or delivery data',
      'with AGENTCC_SIEM_EXPORT_ENABLED on, the list returns export_available true and loopback/non-HTTPS destination creation is refused with HTTP 400',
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

  const destinations = await actor.api.request<{
    status?: boolean;
    result?: { export_available?: boolean; can_manage?: boolean; destinations?: unknown[] };
  }>('get', SIEM_DESTINATIONS);
  const deliveries = await actor.api.request<{
    status?: boolean;
    result?: { deliveries?: unknown[] };
  }>('get', SIEM_DELIVERIES);

  if (destinations.status === 404) {
    expect(deliveries.status).toBe(404);
    expect(JSON.stringify(destinations.body)).not.toContain('signing_secret');
    return;
  }

  expect(destinations.status).toBe(200);
  expect(destinations.body.result?.export_available).toBe(true);
  expect(destinations.body.result?.can_manage).toBe(true);
  expect(Array.isArray(destinations.body.result?.destinations)).toBe(true);
  expect(deliveries.status).toBe(200);
  expect(Array.isArray(deliveries.body.result?.deliveries)).toBe(true);

  const refused = await actor.api.request('post', SIEM_DESTINATIONS, {
    data: {
      name: `e2e-ssrf-probe-${testInfo.workerIndex}`,
      kind: 'webhook',
      url: 'http://127.0.0.1/hook',
      streams: ['audit_events'],
    },
  });
  expect(refused.status).toBe(400);
  expect(JSON.stringify(refused.body)).not.toContain('signing_secret');
});
