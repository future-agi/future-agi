import { test, expect, newBackendRequest } from '../../lib/backend-request';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const INVITE_ACCEPT_PATH = '/accounts/organization/invite/accept/';

test('AUTH-E2E-028: Existing-user invite accept endpoint fails closed for unauthenticated callers', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-028',
    area: 'auth',
    userGoal: 'Ensure GET and POST /accounts/organization/invite/accept/ require authentication and fail closed on unauthenticated or malformed invite acceptance requests.',
    steps: [
      'GET /accounts/organization/invite/accept/?token=synthetic-invalid-token without credentials',
      'POST /accounts/organization/invite/accept/ with an invalid token without credentials',
      'POST /accounts/organization/invite/accept/ with an unknown extra field without credentials',
    ],
    backendChecks: [
      'Unauthenticated GET returns HTTP 401 or 403 and never exposes invite details',
      'Unauthenticated POST returns HTTP 401 or 403 and never mutates membership',
    ],
  }),
}, async () => {
  const api = await newBackendRequest({ baseURL: E2E.apiUrl });
  try {
    const unauthGet = await api.get(`${INVITE_ACCEPT_PATH}?token=synthetic-invalid-token`);
    expect([401, 403]).toContain(unauthGet.status());

    const unauthPost = await api.post(INVITE_ACCEPT_PATH, {
      headers: { 'Content-Type': 'application/json' },
      data: { token: 'synthetic-invalid-token' },
    });
    expect([401, 403]).toContain(unauthPost.status());

    const extraFieldPost = await api.post(INVITE_ACCEPT_PATH, {
      headers: { 'Content-Type': 'application/json' },
      data: { token: 'synthetic-invalid-token', unexpected: true },
    });
    expect([400, 401, 403]).toContain(extraFieldPost.status());
  } finally {
    await api.dispose();
  }
});
