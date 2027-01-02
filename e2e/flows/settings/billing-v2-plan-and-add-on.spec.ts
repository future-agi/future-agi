import type { Page, Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/cloud-billing-page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// Coverage this flow does not claim, and what covers it instead:
// - Stripe itself (prices, proration, payment, webhooks) and the Cloud billing service behind these
//   routes: they live in the private Cloud overlay and its own tests. The public E2E image answers the
//   Billing V2 routes from the test-image fixture in e2e/stack/backend/e2e_google.py, with neutral
//   example prices, so this flow proves the pages and the requests they send, not real billing.
// - Removing or reinstating an add-on, annual billing, Enterprise contracts, spend limits, budgets and
//   retention: frontend/src/sections/settings/{PricingV3,BillingV2,UsageSummaryV2}/__tests__.
//
// Deliberate failures run for this flow, one run per backend check, each failing on that check and no
// earlier one (temporary edits to e2e/stack/backend/e2e_google.py, restored afterwards):
// 1. record checkout_opened with billing_interval "annual": the recorded-events check reports
//    "annual" where the page asked for monthly.
// 2. answer has_payment_method false from the plans route: the post-checkout plans check reports it.
// 3. answer addon_fees_usd 0 with the Security Pack on: the post-purchase plans check reports 0, not 50.

const UI_READY = 60_000;

// e2e/stack/backend/e2e_google.py, the Billing V2 fixture: its seeding route, its checkout page and
// the example catalog it serves (Team $40/mo, Security Pack $50/mo, a $10 sign-up credit, test card).
const FIXTURE_STATE = '/usage/e2e/billing-v2/state/';
const CHECKOUT_PAGE = /\/usage\/e2e\/billing-v2\/checkout\/cs_e2e_[0-9a-f]{24}\/$/;
const TEAM_MONTHLY = '$40';
const PACK_MONTHLY = '$50';
const SIGNUP_CREDIT = '-$10';
const PERIOD_TOTAL = '$80';
const TEST_CARD = { brand: 'visa', last4: '4242', exp_month: 12, exp_year: 2030 };

// frontend/src/utils/axios.js endpoints.settings.v2 (the routes the pages call).
const PLANS = '/usage/v2/plans-and-addons/';
const UPGRADE = '/usage/v2/upgrade-to-payg/';
const ADD_ADDON = '/usage/v2/add-addon/';
const ADDON_PREVIEW = '/usage/v2/addon/preview/';
// frontend/src/routes/paths.js (paths.dashboard.settings.*).
const PRICING_PATH = /\/dashboard\/settings\/pricing$/;

interface FixtureEvent { event: string; session_id?: string; plan?: string; billing_interval?: string; card_id?: string; addon?: string }
interface FixtureState {
  plan: string; interval: string; security_pack: boolean; credit_usd: number;
  card: { id: string; brand: string; last4: string; exp_month: number; exp_year: number } | null;
  events: FixtureEvent[];
}
interface PlansReply { plan_v2: string; security_pack_enabled: boolean; addon_fees_usd: number; has_payment_method: boolean }

// The fixture renews every plan on the 1st of next month (UTC), as its plan/preview answers. The page
// writes that day as "Jan 1, 2027" (billingDay in PricingV3/planChange.js).
function nextRenewal(): string {
  const now = new Date();
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 1))
    .toLocaleDateString('en-US', { timeZone: 'UTC', dateStyle: 'medium' });
}

// frontend/src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.jsx: the sidebar's workspace
// switcher (named after the current workspace) opens a menu whose "Organization settings" row leads to
// Settings -> Usage & Billing. Both are plain clickable rows, so they are found by their text.
async function openOrganizationSettings(page: Page) {
  await page.getByText('Default Workspace', { exact: true }).first().click({ timeout: UI_READY });
  await page.getByText('Organization settings', { exact: true }).click({ timeout: UI_READY });
}

// pages/dashboard/settings and layouts/dashboard/config-navigation.jsx: the Settings rail's
// Organization links, shown on Cloud to the owner.
async function openSettingsPage(page: Page, title: 'Usage & Billing' | 'Plans & Pricing' | 'Billing') {
  await page.getByRole('link', { name: title, exact: true }).click({ timeout: UI_READY });
}

test('SET-E2E-010: a Cloud customer upgrades to Team through checkout, adds the Security Pack, and sees plan, card, add-on fee and credit on Billing and Usage', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-010', area: 'settings',
    userGoal: 'A Cloud organization owner on the free Developer plan sees their plan, upgrades to Team by paying at checkout, adds the Security Pack add-on, and then sees Team, the saved card, the add-on fee and the sign-up credit applied on Billing and Usage & Billing',
    steps: [
      'seed the organization as a new Developer customer on the test-image Billing V2 fixture (no card, $10 sign-up credit)',
      'sign in through the sign-in page and open Organization settings from the workspace switcher: Usage & Billing reads Developer',
      'open Plans & Pricing: Developer is the current plan and the Security Pack cannot be added on it',
      'upgrade to Team: read the charge and renewal in the preview, confirm, pay on the test checkout page and come back to Plans & Pricing with Team current',
      'add the Security Pack: read its charge, renewal and contents, confirm, and see it Active',
      'open Billing: the current period lists the Team minimum, the Security Pack, the sign-up credit and the total, the workspace costs have no usage to split yet, and the checkout card is the default payment method',
      'open Usage & Billing: the plan reads Team with the platform and add-on fees included',
    ],
    backendChecks: [
      'Plans & Pricing posts exactly one upgrade (Team, monthly); the billing fixture opens one checkout session for it, and the page confirms that same session after payment, which saves the test card',
      'The plans route the page reads (/usage/v2/plans-and-addons/) then answers Team with a payment method on file',
      'Plans & Pricing posts exactly one add-on purchase (security_pack); the plans route then answers the Security Pack enabled with its monthly fee in the add-on fees',
    ],
    browserChecks: [
      'Usage & Billing shows the Developer plan before and the Team plan after, with "Includes $40.00 left of your $40.00 monthly commitment" and "Includes $50.00 add-on fees"',
      'the upgrade preview reads Charged today $40 and Next renewal on the 1st of next month at $40/mo; the checkout page names Team at $40 per month',
      'after checkout the Team card is the current plan and the Security Pack card offers Add Security Pack; after the purchase it is Active with Remove add-on',
      'Billing lists Team plan minimum $40, Security Pack $50, Sign-up credit -$10 and Total $80, and visa •••• 4242 as the Default card',
      'Billing shows the owner a Cost by workspace section, which reads "No workspace spend yet" before any billed usage',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // Eighteen browser waits at UI_READY each would be 1080 s; most resolve in a second, so the ceiling is
  // sized for a slow shared runner rather than the sum.
  test.setTimeout(360_000);

  const seeded = await actor.api.post<{ result: FixtureState }>(FIXTURE_STATE, {});
  expect(seeded.result).toMatchObject({ plan: 'developer', card: null, security_pack: false, events: [] });
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    organizationId: actor.organizationId, workspaceId: actor.workspaceId, email: actor.email }) });

  const sent: { method: string; path: string; body: unknown }[] = [];
  page.on('request', (request: Request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET' && path.startsWith('/usage/v2/')) {
      sent.push({ method: request.method(), path, body: request.postDataJSON() });
    }
  });
  const renewal = nextRenewal();
  const main = page.getByRole('main');
  const teamCard = page.getByTestId('v2-plan-card-team');
  const packCard = page.getByTestId('addon-card-security_pack');

  await test.step('sign in and read the Developer plan on Usage & Billing', async () => {
    await signInThroughPage(page, actor);
    await openOrganizationSettings(page);
    await expect(main.getByRole('heading', { name: 'Usage & Billing' })).toBeVisible({ timeout: UI_READY });
    await expect(main.getByText('Developer', { exact: true })).toBeVisible({ timeout: UI_READY });
  });

  await test.step('Plans & Pricing: Developer is current and the Security Pack needs a paid plan', async () => {
    await openSettingsPage(page, 'Plans & Pricing');
    await expect(main.getByRole('heading', { name: 'Plans & Pricing' })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('v2-plan-card-developer').getByRole('button', { name: 'Current plan' }))
      .toBeDisabled({ timeout: UI_READY });
    await expect(packCard.getByRole('button', { name: 'Add Security Pack' })).toBeDisabled();
  });

  const sessionId = await test.step('upgrade to Team and pay at checkout', async () => {
    await teamCard.getByRole('button', { name: 'Upgrade to Team' }).click();
    const preview = page.getByTestId('upgrade-proration-preview');
    await expect(preview).toBeVisible({ timeout: UI_READY });
    await expect(preview.getByText(/^Charged today/).locator('..')).toContainText(TEAM_MONTHLY);
    await expect(preview.getByText(`Next renewal (${renewal})`)).toBeVisible();
    await expect(preview.getByText(`${TEAM_MONTHLY}/mo`, { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Confirm upgrade' }).click();

    await expect(page).toHaveURL(CHECKOUT_PAGE, { timeout: UI_READY });
    await expect(page.getByRole('heading', { name: 'Test checkout' })).toBeVisible();
    await expect(page.getByText(`Subscribe to Team: ${TEAM_MONTHLY} per month`)).toBeVisible();
    const id = new URL(page.url()).pathname.split('/').filter(Boolean).pop()!;
    const confirmed = page.waitForResponse(
      r => new URL(r.url()).pathname === UPGRADE && r.request().method() === 'PUT', { timeout: UI_READY });
    await page.getByRole('button', { name: 'Pay and subscribe' }).click();
    // The fixture answers the confirmation as a paid session still activating (202); the page then
    // polls the plans route until Team shows, as it does on Cloud.
    const confirmation = await confirmed;
    expect(confirmation.status()).toBe(202);
    await expect(page).toHaveURL(PRICING_PATH, { timeout: UI_READY });
    await expect(page.getByText('Plan upgrade is activating — refreshing your plan status.')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText('Plan upgraded successfully!')).toBeVisible({ timeout: UI_READY });
    await expect(teamCard.getByRole('button', { name: 'Current plan' })).toBeDisabled({ timeout: UI_READY });
    await expect(packCard.getByRole('button', { name: 'Add Security Pack' })).toBeEnabled();
    return id;
  });

  await test.step('the billing backend recorded the checkout and the Team plan', async () => {
    expect(sent).toEqual([
      { method: 'POST', path: '/usage/v2/plan/preview/', body: { plan: 'team', billing_interval: 'monthly' } },
      { method: 'POST', path: UPGRADE, body: { plan: 'team', billing_interval: 'monthly' } },
      { method: 'PUT', path: UPGRADE, body: { session_id: sessionId } },
    ]);
    const state = (await actor.api.get<{ result: FixtureState }>(FIXTURE_STATE)).result;
    expect(state.events).toEqual([
      { event: 'checkout_opened', session_id: sessionId, plan: 'team', billing_interval: 'monthly' },
      { event: 'checkout_confirmed', session_id: sessionId, plan: 'team', card_id: state.card?.id },
    ]);
    expect(state.card).toMatchObject(TEST_CARD);
    const plans = (await actor.api.get<{ result: PlansReply }>(PLANS)).result;
    expect(plans).toMatchObject({ plan_v2: 'team', has_payment_method: true, security_pack_enabled: false, addon_fees_usd: 0 });
  });

  await test.step('add the Security Pack', async () => {
    sent.length = 0;
    await packCard.getByRole('button', { name: 'Add Security Pack' }).click();
    const charge = page.getByTestId('exact-charge');
    await expect(charge).toBeVisible({ timeout: UI_READY });
    await expect(charge.getByText('Charged now', { exact: true }).locator('..')).toContainText(PACK_MONTHLY);
    await expect(page.getByTestId('security-pack-contents')).toHaveText('Turns on SAML SSO and audit-log export.');
    const purchased = page.waitForResponse(
      r => new URL(r.url()).pathname === ADD_ADDON && r.request().method() === 'POST', { timeout: UI_READY });
    await page.getByRole('button', { name: `Add for ${PACK_MONTHLY}/mo` }).click();
    expect((await purchased).status()).toBe(200);
    await expect(packCard.getByText('Active', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(packCard.getByRole('button', { name: 'Remove add-on' })).toBeVisible();
    expect(sent).toEqual([
      { method: 'POST', path: ADDON_PREVIEW, body: { addon: 'security_pack' } },
      {
        method: 'POST', path: ADD_ADDON, body: {
          plan: 'security_pack', agreed_amount_cents: 5000, agreed_currency: 'usd', proration_date: expect.any(Number),
        },
      },
    ]);
    const plans = (await actor.api.get<{ result: PlansReply }>(PLANS)).result;
    expect(plans).toMatchObject({ plan_v2: 'team', security_pack_enabled: true, addon_fees_usd: 50 });
  });

  await test.step('Billing lists the period charges, the credit and the card', async () => {
    await openSettingsPage(page, 'Billing');
    await expect(main.getByRole('heading', { name: 'Billing', exact: true })).toBeVisible({ timeout: UI_READY });
    const rows = main.getByRole('row');
    await expect(rows.filter({ hasText: 'Team plan minimum' })).toHaveText(`Team plan minimum${TEAM_MONTHLY}.00`, { timeout: UI_READY });
    await expect(rows.filter({ hasText: 'Security Pack' })).toHaveText(`Security Pack${PACK_MONTHLY}.00`);
    await expect(rows.filter({ hasText: 'Sign-up credit' })).toHaveText(`Sign-up credit${SIGNUP_CREDIT}.00`);
    await expect(rows.filter({ hasText: 'Total' })).toHaveText(`Total${PERIOD_TOTAL}.00`);
    // The fixture bills no metered usage, so the split itself is covered by WorkspaceCostSection.test.jsx.
    // Cost by workspace starts collapsed on Billing; expand it to verify its empty-state message.
    const workspaceCostToggle = main.getByRole('button', { name: /Cost by workspace/i });
    await expect(workspaceCostToggle).toBeVisible({ timeout: UI_READY });
    await expect(workspaceCostToggle).toHaveAttribute('aria-expanded', 'false');
    await workspaceCostToggle.click();
    await expect(main.getByText('No workspace spend yet')).toBeVisible({ timeout: UI_READY });
    await expect(main.getByText(`visa •••• ${TEST_CARD.last4}`)).toBeVisible({ timeout: UI_READY });
    await expect(main.getByText('Default', { exact: true })).toBeVisible();
  });

  await test.step('Usage & Billing reads Team with its fees', async () => {
    await openSettingsPage(page, 'Usage & Billing');
    await expect(main.getByRole('heading', { name: 'Usage & Billing' })).toBeVisible({ timeout: UI_READY });
    await expect(main.getByText('Team', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('usage-platform-fee')).toHaveText(
      `Includes ${TEAM_MONTHLY}.00 left of your ${TEAM_MONTHLY}.00 monthly commitment`);
    await expect(page.getByTestId('usage-addon-fee')).toHaveText(`Includes ${PACK_MONTHLY}.00 add-on fees`);
  });
});
