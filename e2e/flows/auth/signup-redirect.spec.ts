import { test as base, expect } from '@playwright/test';
import { flowAnnotation } from '../../lib/flow-meta';

// Starts from a clean, unauthenticated context to verify the /auth/signup alias.
// The E2E stack is OSS and earlier specs already created an owner, so registration
// is closed for ordinary browsers (OssSetupGuard sends them to login). The synthetic
// browser UA makes deployment-info report a pre-owner install (e2e_google.py), as
// AUTH-E2E-004 does, so the redirect target can render the registration form.
base.use({ userAgent: 'FutureAGI-E2E-Fresh-Signup' });

base('AUTH-E2E-027: /auth/signup redirects to /auth/jwt/register with query and hash intact', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-027',
    area: 'auth',
    userGoal: 'Visiting /auth/signup redirects to the registration page without losing query parameters or hash fragments',
    steps: [
      'open /auth/signup?utm_source=email#start in an unauthenticated pre-owner OSS browser that finished the first-run checks',
      'wait for client-side redirect to /auth/jwt/register',
      'verify query parameters, hash fragment, and registration form visibility',
    ],
    backendChecks: [
      'GET /auth/signup serves the app shell without returning HTTP 404',
    ],
  }),
}, async ({ page }) => {
  // Model a browser that finished the OSS first-run checks so the setup guard allows the register form.
  await page.addInitScript(() => localStorage.setItem('oss_validation_done', 'true'));
  const response = await page.goto('/auth/signup?utm_source=email#start');
  expect(response?.status()).toBeLessThan(400);
  await expect(page).toHaveURL(/\/auth\/jwt\/register\?utm_source=email#start$/, { timeout: 15_000 });
  await expect(page.getByLabel(/email/i)).toBeVisible({ timeout: 15_000 });
});
