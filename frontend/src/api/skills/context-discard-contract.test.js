import { describe, expect, it } from 'vitest';
import { validateContractedRequestConfig } from 'src/api/contracts/openapi-contract';

// Outside production builds the axios contract guard checks each request
// against the generated contract before it is sent. A context draft discard
// sends its revision as a required query parameter and an empty JSON body.
const url = '/model-hub/skills/contexts/0f6b2b3a-6a0e-4f4e-9b8e-3f3c2a1d4e5f/draft/';
const check = (config) => validateContractedRequestConfig({ url, method: 'delete', ...config });

describe('Context draft discard contract', () => {
  it('accepts the revision as a query parameter with an empty body', () => {
    expect(check({ params: { revision: 4 }, data: {} }).ok).toBe(true);
  });

  it('refuses a discard without the revision', () => {
    expect(check({ params: {}, data: {} }).ok).toBe(false);
  });

  it('refuses the old body-only revision shape', () => {
    expect(check({ data: { revision: 4 } }).ok).toBe(false);
  });

  it('refuses a discard without a body', () => {
    expect(check({ params: { revision: 4 } }).ok).toBe(false);
  });

  it('refuses a negative revision', () => {
    expect(check({ params: { revision: -1 }, data: {} }).ok).toBe(false);
  });
});
