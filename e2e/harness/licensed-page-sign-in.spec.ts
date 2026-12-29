import { test, expect, signInThroughPage } from '../lib/licensed-page-sign-in';
// The prefix as lib/licensed-customer.ts exports it, so the first test fails if that prefix changes
// and the label lib/licensed-page-sign-in.ts provisions with does not follow.
import { LICENSED_EMAIL_PREFIX } from '../lib/licensed-customer';

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// src/hooks/useCapabilities.js reads this, once per page load (staleTime: Infinity); the dashboard
// layout and its sidebar (layouts/dashboard/index.jsx, config-navigation.jsx) read it through that hook.
// futureagi/tfc/capabilities/views.py CapabilitiesView is IsAuthenticated, so a read made before the
// sign-in is refused, never 200.
const CAPABILITIES = '/api/capabilities/';

// e2e/stack/backend/settings_e2e.py E2E_LICENSED_FEATURES.
const LICENSED = ['instant_eval', 'insights', 'turing_models'];

interface Capabilities { features: Record<string, { allowed: boolean; reason_code: string | null }> }

// harness/licensed-customer.spec.ts pins the other half: an ordinary org on the same stack is still
// refused. These two pin the licensed actor that signs in through the page.
test('the licensed page-sign-in actor signed up with the licensed prefix, and its org may use Instant eval, Insights and the Turing models Insights runs on', async ({ actor }, testInfo) => {
  await testInfo.attach('licensed-page-sign-in', { contentType: 'application/json',
    body: JSON.stringify({ email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
  expect(actor.email.startsWith(LICENSED_EMAIL_PREFIX), actor.email).toBe(true);

  const direct = await actor.api.get<Capabilities>(CAPABILITIES);
  for (const feature of LICENSED) {
    expect(direct.features[feature]).toMatchObject({ allowed: true, reason_code: null });
  }
});

test('signInThroughPage signs the licensed actor in through the form and into the app, and the app\'s own capabilities read allows Insights', async ({ page, actor }, testInfo) => {
  await testInfo.attach('licensed-page-sign-in', { contentType: 'application/json',
    body: JSON.stringify({ email: actor.email, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });
  // The read the app makes once signed in, armed before the sign-in because the app makes it as the
  // dashboard first loads. Matched on the GET and its 200 status, not on the body, so a licence refusal
  // (200, allowed: false) is quoted by the assertion below instead of ending in a timeout.
  // Two UI_READY: the wait spans the sign-in (signInThroughPage's own UI_READY) and the dashboard's first
  // load, which makes the read; README "UI_READY" makes it one action's budget, and
  // flows/simulate/run-ask-ticked-calls.spec.ts gives its sign-in step 2 * UI_READY the same way.
  const booted = page.waitForResponse(r => new URL(r.url()).pathname === CAPABILITIES
    && r.request().method() === 'GET' && r.status() === 200, { timeout: 2 * UI_READY });
  // signInThroughPage's own wait proves the fixture's organization setup ran: without it the app holds
  // the page at /auth/jwt/setup-org and the helper throws, naming that page (lib/page-sign-in.ts).
  await signInThroughPage(page, actor);
  // Where sign-in lands, as flows/simulate/run-ask-ticked-calls.spec.ts waits for it.
  await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });

  const read = await (await booted).json() as Capabilities;
  await testInfo.attach('capabilities-read', { contentType: 'application/json', body: JSON.stringify(read.features) });
  expect(read.features.insights).toMatchObject({ allowed: true, reason_code: null });
});
