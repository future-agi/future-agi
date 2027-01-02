import { describe, expect, it } from 'vitest';
import { validateContractedRequestConfig } from 'src/api/contracts/openapi-contract';

// Outside production builds the axios contract guard checks a request against
// the generated contract before it is sent. The library sends every list field
// in the body of POST /model-hub/skills/search/, so the frontmatter filter, the
// evidence filters and the typed text need these fields in that body's contract.
describe('Skills library search request contract', () => {
  it.each([
    [{ page: 1, frontmatter_key: 'metadata.owner', frontmatter_op: 'contains', frontmatter_value: 'ali' }],
    [{ page: 1, frontmatter_key: 'review', frontmatter_op: 'is_set' }],
    [{ page: 1, frontmatter_key: 'metadata.owner', frontmatter_op: 'starts_with', frontmatter_value: 'pay' }],
    [{ page: 1, frontmatter_key: 'license', frontmatter_op: 'ends_with', frontmatter_value: '2.0' }],
    // The library's evidence filters, each at a value the server accepts.
    [{ page: 2, page_size: 50, content_search: 'escalation policy', latest_test_failed: true, regressed_after_last_label_move: true, no_runtime_load_days: 30, used_by_agent_id: '3f2b8c1e-5d4a-4e6f-9a7b-0c1d2e3f4a5b' }],
    [{ page: 1, tag: ['billing', 'support'], label: ['production'] }],
    [{ page: 1, search: 'frontmatter.metadata.owner:support' }],
  ])('accepts %o as the library search body', (data) => {
    const result = validateContractedRequestConfig({ url: '/model-hub/skills/search/', method: 'post', data });
    expect(result.ok).toBe(true);
    expect(result.endpoint?.template).toBe('/model-hub/skills/search/');
  });
});
