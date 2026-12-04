import { request as pwRequest } from '@playwright/test';
import { test as base, expect } from './fixtures';
import { E2E } from './env';
import { provisionActor } from './provisioning';

// The Cloud-billing test customer: sends the synthetic User-Agent recognised
// ONLY by the E2E image (E2E_CLOUD_BILLING_UA in e2e/stack/backend/settings_e2e.py
// and e2e/stack/backend/e2e_google.py). Every ordinary E2E org keeps the stack's
// OSS (billing_off) behaviour so existing flows and entitlement checks stay untouched.
export const CLOUD_BILLING_USER_AGENT = 'FutureAGI-E2E-Cloud-Billing';

export const test = base.extend({
  userAgent: CLOUD_BILLING_USER_AGENT,

  actor: [async ({}, use, workerInfo) => {
    const req = await pwRequest.newContext({
      baseURL: E2E.apiUrl,
      userAgent: CLOUD_BILLING_USER_AGENT,
    });
    const actor = await provisionActor(req, `cloudbill-w${workerInfo.workerIndex}`);
    await use(actor);
    await req.dispose();
  }, { scope: 'worker' }],
});

export { expect };
