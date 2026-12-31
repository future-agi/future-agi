import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

const CATALOG = '/agentcc/connectors/catalog/';
const ORG_CONFIGS = '/agentcc/org-configs/';
const CREDENTIALS = '/agentcc/mcp/credentials/';
const EVENT = 'checkout.session.completed';

interface Refusal { status: false; code: string }
interface CatalogApp {
  result: {
    has_triggers: boolean;
    providers: { id: string; triggers?: { events: { event: string; delivery: string }[] } }[];
  };
}

// A real vendor has to accept a key before a catalog app is connected, so this
// flow connects none. Setting a webhook up and delivering a signed event to it
// is proven on a running gateway in
// agentcc-gateway/cmd/agentcc/webhook_setup_e2e_test.go.
test('GW-E2E-096: Webhook setup of a connection is refused to everybody it does not belong to, and repeats no signing secret', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-096',
    area: 'gateway',
    userGoal: 'Only an Owner or Admin sets up the webhooks of the organization\'s connection, only its owner those of a personal account, and a signing secret that was typed never comes back',
    steps: [
      'read which catalog apps send webhooks and which are polled',
      'add a shared and a per-person MCP server to the organization, and store the shared key',
      'as a member and a viewer, try to reveal, rotate, save and clear the signing secret of the shared connection',
      'as the owner, try the same on the per-person server before connecting an account to it',
      'as the owner of another organization, and for an unknown connection, try to read and change the setup',
      'as the owner, send a request without an event, with an unknown field and with a signing secret that is too long',
      'as the owner, save a signing secret for a connection whose app declares no webhook event',
    ],
    backendChecks: [
      'GET /agentcc/connectors/catalog/{app_id}/ declares webhook events for Stripe and only polled ones for Gmail',
      'POST reveal/ and rotate/, PUT and DELETE vendor-secret/ answer a member with 403 not_admin and a viewer with 403',
      'Every method answers 409 connector_not_connected for a per-person server without an account of the caller',
      'Every method answers 404 server_not_found across organizations and for an unknown connection',
      'Malformed requests answer 400, and no answer holds the signing secret that was sent',
      'A connection without declared events gets no webhook address and no secret',
    ],
  }),
}, async ({ scopeActors }, testInfo) => {
  const { ownerA: owner, ownerB: stranger, member, viewer } = scopeActors;
  const suffix = `${testInfo.workerIndex}${Date.now().toString(36).slice(-5)}`;
  const shared = `hooks-shared-${suffix}`;
  const personal = `hooks-own-${suffix}`;
  const typed = `e2e-vendor-signing-${suffix}`;
  const setup = (serverId: string) => `/agentcc/connectors/servers/${serverId}/webhooks/`;

  /** Every request that shows or changes a signing secret. */
  const changes = async (actor: ScopeActor, serverId: string) => [
    await scopeActors.send<Refusal>(actor, 'POST', `${setup(serverId)}reveal/`, { event: EVENT }),
    await scopeActors.send<Refusal>(actor, 'POST', `${setup(serverId)}rotate/`, { event: EVENT }),
    await scopeActors.send<Refusal>(actor, 'PUT', `${setup(serverId)}vendor-secret/`, { event: EVENT, secret: typed }),
    await scopeActors.send<Refusal>(actor, 'DELETE', `${setup(serverId)}vendor-secret/`, undefined, { event: EVENT }),
  ];
  const read = (actor: ScopeActor, serverId: string) =>
    scopeActors.send<Refusal>(actor, 'GET', setup(serverId));

  await test.step('the catalog tells which apps send webhooks', async () => {
    const deliveries = async (app: string, provider: string) => {
      const reply = await scopeActors.send<CatalogApp>(owner, 'GET', `${CATALOG}${app}/`);
      expect(reply.status).toBe(200);
      expect(reply.body.result.has_triggers).toBe(true);
      return reply.body.result.providers.find((row) => row.id === provider)?.triggers?.events ?? [];
    };
    expect(await deliveries('stripe', 'agent-key')).toContainEqual(
      expect.objectContaining({ event: EVENT, delivery: 'webhook' }));
    expect((await deliveries('gmail', 'futureagi-rest')).map((row) => row.delivery)).toEqual(['poll']);
  });

  await test.step('the organization has a shared and a per-person connection', async () => {
    const config = await scopeActors.send(owner, 'POST', ORG_CONFIGS, {
      mcp: {
        enabled: true,
        servers: {
          [shared]: { url: `https://${shared}.example.test/mcp`, transport: 'http' },
          [personal]: { url: `https://${personal}.example.test/mcp`, transport: 'http', credential: { mode: 'per_user' } },
        },
      },
      change_description: 'GW-E2E-096 seed connections',
    });
    expect([200, 201]).toContain(config.status);
    const credential = await scopeActors.send(owner, 'POST', CREDENTIALS, {
      server_id: shared, kind: 'bearer', value: `e2e-upstream-${suffix}`,
    });
    expect(credential.status).toBe(201);
  });

  await test.step('a member and a viewer see and change no secret of the organization', async () => {
    for (const reply of await changes(member, shared)) {
      expect(reply.status).toBe(403);
      expect(reply.body.code).toBe('not_admin');
      expect(JSON.stringify(reply.body)).not.toContain(typed);
    }
    for (const reply of await changes(viewer, shared)) expect(reply.status).toBe(403);
  });

  await test.step('a personal account that is not connected has no webhooks, also not for the owner', async () => {
    for (const actor of [owner, member]) {
      for (const reply of [await read(actor, personal), ...await changes(actor, personal)]) {
        expect(reply.status).toBe(409);
        expect(reply.body.code).toBe('connector_not_connected');
      }
    }
  });

  await test.step('another organization and an unknown connection get the same answer', async () => {
    for (const [actor, serverId] of [[stranger, shared], [stranger, personal], [owner, `missing-${suffix}`]] as const) {
      for (const reply of [await read(actor, serverId), ...await changes(actor, serverId)]) {
        expect(reply.status).toBe(404);
        expect(reply.body.code).toBe('server_not_found');
      }
    }
  });

  await test.step('a malformed request is refused without repeating the secret', async () => {
    const tooLong = typed.repeat(40);
    for (const [method, path, body] of [
      ['POST', 'reveal/', {}],
      ['POST', 'rotate/', { event: EVENT, org_id: stranger.organizationId }],
      ['PUT', 'vendor-secret/', { event: EVENT }],
      ['PUT', 'vendor-secret/', { event: EVENT, secret: tooLong }],
    ] as const) {
      const reply = await scopeActors.send(owner, method, `${setup(shared)}${path}`, body);
      expect(reply.status).toBe(400);
      expect(JSON.stringify(reply.body)).not.toContain(typed);
    }
  });

  await test.step('a connection without webhook events gets no address and no secret', async () => {
    // 409 from a gateway that runs triggers, 503 from one that has no store for them.
    for (const reply of [await read(owner, shared), ...await changes(owner, shared)]) {
      expect([409, 503]).toContain(reply.status);
      expect(['connector_not_connected', 'webhook_setup_unavailable']).toContain(reply.body.code);
      const answer = JSON.stringify(reply.body);
      expect(answer).not.toContain(typed);
      expect(answer).not.toContain('/v1/connectors/triggers/');
    }
  });
});
