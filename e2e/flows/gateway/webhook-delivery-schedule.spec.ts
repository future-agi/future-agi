import { newBackendRequest } from '../../lib/backend-request';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// agentcc/urls.py: AgentccWebhookViewSet, AgentccWebhookEventViewSet, and the
// endpoint the gateway posts its request logs to, with the secret it uses.
const WEBHOOKS = '/agentcc/webhooks/';
const EVENTS = '/agentcc/webhook-events/';
const LOGS_WEBHOOK_PATH = '/agentcc/webhook/logs/';
const WEBHOOK_SECRET = process.env.AGENTCC_WEBHOOK_SECRET || 'e2e-agentcc-webhook-secret';
// A public address, so that it can be saved without DNS, on the discard port:
// no connection opens, so nothing is sent.
const UNREACHABLE = 'https://1.1.1.1:9/hook';
// The second attempt takes at most 30 s (retry delay after the first failure,
// webhook_delivery.py) + 30 s (agentcc-webhook-delivery interval,
// tfc/temporal/schedules/agentcc_alerts.py) + 10 s (connection timeout) = 70 s.
// The rest is for a loaded runner.
const SECOND_ATTEMPT = { timeout: 150_000, intervals: [2_000, 5_000] };

type WebhookEvent = {
  id: string;
  webhook: string;
  status: string;
  attempts: number;
  payload: { request_id: string };
};

test('GW-E2E-061: A webhook delivery that failed is sent again with no new gateway traffic', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-061',
    area: 'gateway',
    userGoal: 'A gateway admin can rely on a failed webhook delivery being sent again by itself',
    steps: [
      'create a webhook whose URL cannot be reached',
      'deliver one gateway request on the logs webhook, which makes the first attempt',
      'send nothing more, and wait for the next attempt',
    ],
    backendChecks: [
      'the delivery has one failed attempt and is still pending after the request is logged',
      'the delivery gets a second attempt, which only the schedule can make: no other request was logged',
    ],
  }),
}, async ({ actor }, testInfo) => {
  test.setTimeout(300_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const requestId = `e2e-hook-${suffix}`;
  const webhook = (await actor.api.post<{ result: { id: string } }>(WEBHOOKS, {
    name: `e2e-hook-${suffix}`,
    url: UNREACHABLE,
    events: ['request.completed'],
  })).result;
  await testInfo.attach('webhook-id', { body: webhook.id, contentType: 'text/plain' });
  const deliveries = async () =>
    (await actor.api.get<{ result: WebhookEvent[] }>(EVENTS)).result.filter(event => event.webhook === webhook.id);

  const req = await newBackendRequest();
  try {
    const key = await actor.api.post<{ result: { gateway_key_id: string } }>('/agentcc/api-keys/', {
      name: `e2e-hook-${suffix}`,
    });
    const logged = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK_PATH}`, {
      headers: { 'X-Webhook-Secret': WEBHOOK_SECRET },
      data: {
        logs: [{
          request_id: requestId,
          auth_key_id: key.result.gateway_key_id,
          model: 'gpt-4o-mini',
          provider: 'openai',
          status_code: 200,
          latency_ms: 120,
          total_tokens: 42,
          cost: '0.000420',
          timestamp: new Date().toISOString(),
          metadata: { org_id: actor.organizationId },
        }],
      },
    });
    expect(logged.status(), await logged.text()).toBe(200);
    // The schedule can take the first attempt too; it is then stored a moment later.
    await expect.poll(async () => (await deliveries())[0]?.attempts, { timeout: 30_000 }).toBe(1);
    const first = await deliveries();
    expect(first).toHaveLength(1);
    expect(first[0]).toMatchObject({ status: 'pending', payload: { request_id: requestId } });

    await expect.poll(async () => (await deliveries())[0]?.attempts, SECOND_ATTEMPT).toBeGreaterThanOrEqual(2);
    // Logging a request also sends the organization's due deliveries. Any
    // logged request adds a delivery here, so one delivery means none was.
    expect(await deliveries()).toHaveLength(1);
  } finally {
    await actor.api.delete(`${WEBHOOKS}${webhook.id}/`);
    await req.dispose();
  }
});
