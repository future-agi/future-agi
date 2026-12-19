import { test, expect, signInThroughPage } from '../../lib/cloud-billing-page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// e2e/stack/backend/e2e_google.py: deterministic Billing V2 fixture routes.
const FIXTURE_STATE = '/usage/e2e/billing-v2/state/';
const PLANS = '/usage/v2/plans-and-addons/';

interface FixtureState {
  plan: string;
  security_pack: boolean;
  credit_usd: number;
}
interface PlansReply {
  plan_v2: string;
  security_pack_enabled: boolean;
  has_payment_method: boolean;
}

test('SET-E2E-016: CLI and TUI billing shortcut URLs redirect to Settings Billing and Plans & Pricing', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-016',
    area: 'settings',
    userGoal: 'A signed-in Cloud organization owner opening the /billing, /billing/credits, and /billing/subscribe shortcut URLs lands on the matching Settings Billing and Plans & Pricing views',
    steps: [
      'seed the organization as a Developer customer on the Billing V2 fixture',
      'sign in through the sign-in page',
      'open /billing and verify redirect to /dashboard/settings/billing with the Billing view visible',
      'open /billing/credits and verify redirect to /dashboard/settings/billing#credits with the hash preserved',
      'open /billing/subscribe and verify redirect to /dashboard/settings/pricing with Plans & Pricing visible and Developer marked current',
    ],
    backendChecks: [
      'GET /usage/v2/plans-and-addons/ reports the seeded Developer plan matching the Plans & Pricing view',
    ],
    browserChecks: [
      '/billing redirects to /dashboard/settings/billing and renders the Billing heading',
      '/billing/credits redirects to /dashboard/settings/billing#credits preserving the #credits hash',
      '/billing/subscribe redirects to /dashboard/settings/pricing and shows Developer as Current plan',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(240_000);

  const seeded = await actor.api.post<{ result: FixtureState }>(FIXTURE_STATE, {});
  expect(seeded.result).toMatchObject({ plan: 'developer', security_pack: false, credit_usd: 10 });
  await testInfo.attach('seeded', {
    contentType: 'application/json',
    body: JSON.stringify({ organizationId: actor.organizationId, workspaceId: actor.workspaceId }),
  });

  const main = page.getByRole('main');

  await test.step('sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
  });

  await test.step('/billing redirects to Settings > Billing', async () => {
    // journey: CLI/TUI shortcut URL under test
    await page.goto('/billing', { waitUntil: 'domcontentloaded' });
    await expect(page).toHaveURL(/\/dashboard\/settings\/billing$/, { timeout: UI_READY });
    await expect(main.getByRole('heading', { name: 'Billing', exact: true })).toBeVisible({ timeout: UI_READY });
  });

  await test.step('/billing/credits redirects to Settings > Billing preserving #credits', async () => {
    // journey: CLI/TUI shortcut URL under test
    await page.goto('/billing/credits', { waitUntil: 'domcontentloaded' });
    await expect(page).toHaveURL(/\/dashboard\/settings\/billing#credits$/, { timeout: UI_READY });
    await expect(main.getByRole('heading', { name: 'Billing', exact: true })).toBeVisible({ timeout: UI_READY });
  });

  await test.step('/billing/subscribe redirects to Settings > Plans & Pricing', async () => {
    // journey: CLI/TUI shortcut URL under test
    await page.goto('/billing/subscribe', { waitUntil: 'domcontentloaded' });
    await expect(page).toHaveURL(/\/dashboard\/settings\/pricing$/, { timeout: UI_READY });
    await expect(main.getByRole('heading', { name: 'Plans & Pricing' })).toBeVisible({ timeout: UI_READY });
    await expect(
      page.getByTestId('v2-plan-card-developer').getByRole('button', { name: 'Current plan' }),
    ).toBeDisabled({ timeout: UI_READY });

    const plans = (await actor.api.get<{ result: PlansReply }>(PLANS)).result;
    expect(plans).toMatchObject({ plan_v2: 'developer', security_pack_enabled: false, has_payment_method: false });
  });
});
