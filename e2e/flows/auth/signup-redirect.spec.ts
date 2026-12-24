import { test as base, expect } from '@playwright/test';
import { flowAnnotation } from '../../lib/flow-meta';

// Use the E2E fresh-signup UA (same pattern as signup-demo-traces.spec.ts) so the
// shared-DB E2E stack reports a pre-owner install and OssSetupGuard does not
// immediately bounce /auth/jwt/register to /auth/jwt/login after earlier specs.
base.use({ userAgent: 'FutureAGI-E2E-Fresh-Signup' });

// Starts from a clean, unauthenticated context to verify the /auth/signup alias.
base('AUTH-E2E-027: /auth/signup redirects to /auth/jwt/register with query and hash intact', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-027',
    area: 'auth',
    userGoal: 'Visiting /auth/signup redirects to the registration page without losing query parameters or hash fragments',
    steps: [
      'open /auth/signup?utm_source=email#start in an unauthenticated browser context',
      'wait for client-side redirect to /auth/jwt/register',
      'verify query parameters, hash fragment, and registration form visibility',
    ],
    backendChecks: [
      'GET /auth/signup serves the app shell without returning HTTP 404',
    ],
  }),
}, async ({ page }) => {
  // Mark OSS first-run checks done (same pattern as region-select.spec.ts) so
  // OssSetupGuard renders /auth/jwt/register instead of redirecting to /setup.
  await page.addInitScript(() => localStorage.setItem('oss_validation_done', 'true'));
  const response = await page.goto('/auth/signup?utm_source=email#start');
  expect(response?.status()).toBeLessThan(400);
  await expect(page).toHaveURL(/\/auth\/jwt\/register\?utm_source=email#start$/, { timeout: 15_000 });
  await expect(page.getByLabel(/Full Name/i)).toBeVisible({ timeout: 15_000 });
  await expect(page.getByLabel(/email/i)).toBeVisible({ timeout: 15_000 });
});
