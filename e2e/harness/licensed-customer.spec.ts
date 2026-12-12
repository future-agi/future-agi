import { test, expect, LICENSED_EMAIL_PREFIX } from '../lib/licensed-customer';
import { test as ordinaryTest, expect as ordinaryExpect } from '../lib/fresh-actor';

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// src/hooks/useCapabilities.js reads this; CapabilityGate decides from it.
const CAPABILITIES = '/api/capabilities/';

// e2e/stack/backend/settings_e2e.py E2E_LICENSED_FEATURES.
const LICENSED = ['instant_eval', 'insights', 'turing_models', 'error_feed', 'fix_my_agent'];
// The Error Feed list (tracer/views/feed, ErrorFeedLicenseRequired) and the Epoch list
// (simulate/views/agent_fix.py), each refused with 402 to an unlicensed org.
const LICENSED_READS: [string, string][] = [
  ['error_feed', '/tracer/feed/issues/'],
  ['fix_my_agent', '/simulate/api/agent-fix-runs/'],
];

interface Capabilities { features: Record<string, { allowed: boolean; reason_code: string | null }> }
interface Refusal { code?: string; error?: { detail?: { feature?: string } } }

// The second test below is the other half: an ordinary org on the same stack
// is still refused, so the unlock is limited to the licensed org. OBS-E2E-053,
// OBS-E2E-058, EVAL-E2E-011 and SET-E2E-009 pin the same refusal through the UI.
test('the licensed-customer actor may use Instant eval, Insights, the Turing models Insights runs on, Error Feed and Epoch, and the signed-in page reads that', async ({ page, actor }, testInfo) => {
  await testInfo.attach('licensed-customer', { contentType: 'application/json',
    body: JSON.stringify({ email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
  expect(actor.email.startsWith(LICENSED_EMAIL_PREFIX)).toBe(true);

  const direct = await actor.api.get<Capabilities>(CAPABILITIES);
  for (const feature of LICENSED) {
    expect(direct.features[feature]).toMatchObject({ allowed: true, reason_code: null });
  }

  // The read the app makes at boot, with the page's own org header.
  const booted = page.waitForResponse(r => new URL(r.url()).pathname === CAPABILITIES
    && r.request().method() === 'GET' && r.status() === 200, { timeout: UI_READY });
  await page.goto('/dashboard/observe');
  const read = await (await booted).json() as Capabilities;
  for (const feature of LICENSED) {
    expect(read.features[feature]).toMatchObject({ allowed: true, reason_code: null });
  }
});

ordinaryTest('an ordinary org on the same stack is still refused Instant eval, Insights, Turing models, Error Feed and Epoch', async ({ actor }, testInfo) => {
  await testInfo.attach('ordinary-actor', { contentType: 'application/json',
    body: JSON.stringify({ email: actor.email, organizationId: actor.organizationId }) });
  ordinaryExpect(actor.email.startsWith(LICENSED_EMAIL_PREFIX)).toBe(false);
  const read = await actor.api.get<Capabilities>(CAPABILITIES);
  for (const feature of LICENSED) {
    ordinaryExpect(read.features[feature]).toMatchObject({ allowed: false, reason_code: 'LICENSE_MISSING' });
  }
  for (const [feature, path] of LICENSED_READS) {
    const refused = await actor.api.request<Refusal>('get', path);
    ordinaryExpect(refused.status, feature).toBe(402);
    ordinaryExpect(refused.body).toMatchObject({ code: 'LICENSE_MISSING', error: { detail: { feature } } });
  }
});
