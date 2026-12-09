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
    [{ frontmatter_key: 'metadata.owner', frontmatter_op: 'starts_with', frontmatter_value: 'ops' }],
    [{ frontmatter_key: 'metadata.owner', frontmatter_op: 'ends_with', frontmatter_value: 'ops' }],
    [{ content_search: 'handoff', latest_test_failed: true, regressed_after_last_label_move: true, no_runtime_load_days: 7, used_by_agent_id: '00000000-1111-2222-3333-444444444444' }],
    [{ page: 1, search: 'frontmatter.metadata.owner:support' }],
  ])('accepts %o as the library search body', (data) => {
    const result = validateContractedRequestConfig({ url: '/model-hub/skills/search/', method: 'post', data });
    expect(result.ok).toBe(true);
    expect(result.endpoint?.template).toBe('/model-hub/skills/search/');
  });
});
