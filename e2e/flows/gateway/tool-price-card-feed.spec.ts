import type { APIResponse } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: the managed MCP tool price-card feed is an internal route agentcc-gateway reads; no page
// calls it.
//
// agentcc/urls.py (agentcc-internal-mcp-tool-price-cards, mounted at agentcc/) and
// agentcc/views/managed_tool_pricing.py ManagedToolPriceCardsInternalView: it answers only a bearer
// equal to the backend's AGENTCC_ADMIN_TOKEN. The E2E stack sets no admin token (it is empty for the
// backend and the gateway alike), so on this stack the feed must refuse every caller; the cards
// themselves are covered by agentcc/tests and the gateway's own tests.
const FEED = '/agentcc/internal/mcp/tool-price-cards/';
// rest_framework.exceptions.NotAuthenticated, as the view raises it. The view has no authentication
// classes, so DRF has no WWW-Authenticate challenge to send and answers it with 403, not 401.
const NOT_AUTHENTICATED = 'Authentication credentials were not provided.';
const REFUSED = 403;
// An internal-call marker header on its own is not a credential.
const GATEWAY_INTERNAL_HEADER = 'X-Agentcc-MCP-Internal';

async function read(response: APIResponse) {
  return { status: response.status(), body: await response.json().catch(() => null) };
}

test('GW-E2E-025: the managed MCP tool price-card feed refuses every caller without the gateway admin credential', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-025', area: 'gateway',
    userGoal: 'Verified managed MCP tool prices are served only to the gateway\'s admin credential: an anonymous caller, a signed-in organization owner, an organization API key, a guessed admin token and the gateway\'s internal header are all refused.',
    steps: [
      'read the feed with no credential',
      'read it with the owner\'s browser access token',
      'read it with the organization API key pair',
      'read it with a guessed admin bearer token',
      'read it with the gateway internal header',
    ],
    backendChecks: [
      'Each read is refused with HTTP 403 and the not-authenticated detail, and no response carries price cards.',
    ],
  }),
}, async ({ actor, request }, testInfo) => {
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
  const callers: Record<string, Record<string, string>> = {
    anonymous: {},
    'owner browser token': { Authorization: `Bearer ${actor.tokens.access}`,
      'X-Organization-Id': actor.organizationId, 'X-Workspace-Id': actor.workspaceId },
    'organization API key': { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey },
    'guessed admin token': { Authorization: `Bearer e2e-not-the-admin-token-${testInfo.workerIndex}` },
    'gateway internal header': { [GATEWAY_INTERNAL_HEADER]: 'true' },
  };
  for (const [who, headers] of Object.entries(callers)) {
    await test.step(`refuse the ${who}`, async () => {
      const reply = await read(await request.get(`${E2E.apiUrl}${FEED}`, { headers, failOnStatusCode: false }));
      expect(reply.status, who).toBe(REFUSED);
      expect(JSON.stringify(reply.body), who).toContain(NOT_AUTHENTICATED);
      expect(JSON.stringify(reply.body), who).not.toContain('cards');
    });
  }
});
