import { newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// futureagi/tfc/urls.py backend-metrics: Prometheus scrapes the API server itself, not the web app.
const METRICS_URL = `${E2E.apiUrl}/metrics`;
// futureagi/tracer/services/eval_tasks/queue_metrics.py: the prefix of every metric family.
const METRIC_PREFIX = 'futureagi_';

test('SET-E2E-021: deployment metrics stay closed to callers without the scrape token', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-021',
    area: 'settings',
    userGoal: 'An operator relies on the deployment-wide Prometheus metrics being readable only with the scrape token, '
      + 'so neither an anonymous caller nor a signed-in user of one organization can read them',
    steps: [
      'scrape GET /metrics on the API server without credentials',
      'scrape it with a Bearer token that is not the scrape token',
      'scrape it with the access token of a signed-in organization owner',
      'send POST /metrics',
    ],
    backendChecks: [
      'each scrape answers 401 with a Bearer challenge and Cache-Control: no-store, and its body carries no metric',
      'POST answers 405 and names GET as the allowed method',
    ],
  }),
}, async ({ actor }, testInfo) => {
  const callers: { name: string; headers: Record<string, string> }[] = [
    { name: 'no credentials', headers: {} },
    { name: 'an unknown Bearer token', headers: { Authorization: 'Bearer not-the-scrape-token' } },
    { name: 'a signed-in user', headers: { Authorization: `Bearer ${actor.tokens.access}` } },
  ];

  const api = await newBackendRequest();
  try {
    for (const { name, headers } of callers) {
      await test.step(`api: a scrape with ${name} is refused`, async () => {
        const response = await api.get(METRICS_URL, { headers });
        const body = await response.text();
        await testInfo.attach(`scrape with ${name}`, {
          contentType: 'application/json',
          body: JSON.stringify({ status: response.status(), body }),
        });
        expect(response.status()).toBe(401);
        expect(response.headers()['www-authenticate']).toBe('Bearer');
        expect(response.headers()['cache-control']).toBe('no-store');
        expect(body).not.toContain(METRIC_PREFIX);
      });
    }

    await test.step('api: the endpoint is read-only', async () => {
      const response = await api.post(METRICS_URL);
      expect(response.status()).toBe(405);
      expect(response.headers()['allow']).toBe('GET');
    });
  } finally {
    await api.dispose();
  }
});
