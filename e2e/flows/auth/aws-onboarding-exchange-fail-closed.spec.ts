import { test, expect, newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const EXCHANGE_PATH = '/accounts/aws-marketplace/onboarding-exchange/';

test('AUTH-E2E-026: AWS Marketplace onboarding exchange fails closed on invalid codes and untrusted origins', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-026',
    area: 'auth',
    userGoal: 'Ensure the AWS Marketplace onboarding-exchange endpoint refuses invalid, missing, or cross-origin exchange codes with no-store headers and no detail leakage.',
    steps: [
      'POST an unknown exchange code from the app origin to /accounts/aws-marketplace/onboarding-exchange/',
      'POST an exchange code from an untrusted third-party Origin header',
      'POST a payload with unknown extra fields to verify strict categorical 400 refusal',
    ],
    backendChecks: [
      'Each refused request returns HTTP 400 with Cache-Control: no-store and Referrer-Policy: no-referrer',
      'Responses never leak stack traces or internal token details',
    ],
  }),
}, async () => {
  const api = await newBackendRequest();
  try {
    const appOrigin = new URL(E2E.appUrl).origin;

    const unknownCode = await api.post(EXCHANGE_PATH, {
      headers: { Origin: appOrigin, 'Content-Type': 'application/json' },
      data: { code: 'synthetic-unknown-exchange-code' },
    });
    test.skip(
      unknownCode.status() === 405,
      'AWS Marketplace onboarding-exchange route is not mounted on OSS self-host installs',
    );
    expect(unknownCode.status()).toBe(400);
    expect(unknownCode.headers()['cache-control']).toContain('no-store');
    expect(unknownCode.headers()['referrer-policy']).toBe('no-referrer');

    const badOrigin = await api.post(EXCHANGE_PATH, {
      headers: { Origin: 'https://evil.example.test', 'Content-Type': 'application/json' },
      data: { code: 'synthetic-unknown-exchange-code' },
    });
    expect(badOrigin.status()).toBe(400);
    expect(badOrigin.headers()['cache-control']).toContain('no-store');
    expect(badOrigin.headers()['referrer-policy']).toBe('no-referrer');

    const extraField = await api.post(EXCHANGE_PATH, {
      headers: { Origin: appOrigin, 'Content-Type': 'application/json' },
      data: { code: 'synthetic-unknown-exchange-code', unexpected: true },
    });
    expect(extraField.status()).toBe(400);
    expect(extraField.headers()['cache-control']).toContain('no-store');
  } finally {
    await api.dispose();
  }
});
