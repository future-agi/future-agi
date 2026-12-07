import { describe, expect, it } from 'vitest';
import { validateContractedRequestConfig } from 'src/api/contracts/openapi-contract';

// Outside production builds the axios contract guard rejects undeclared query
// params before a request is sent, so the library's frontmatter filter needs
// these params in the generated contract.
describe('Skills library frontmatter filter contract', () => {
  it.each([
    [{ page: 1, frontmatter_key: 'metadata.owner', frontmatter_op: 'contains', frontmatter_value: 'ali' }],
    [{ page: 1, frontmatter_key: 'review', frontmatter_op: 'is_set' }],
    [{ frontmatter_key: 'metadata.owner', frontmatter_op: 'starts_with', frontmatter_value: 'ops' }],
    [{ frontmatter_key: 'metadata.owner', frontmatter_op: 'ends_with', frontmatter_value: 'ops' }],
    [{ content_search: 'handoff', latest_test_failed: true, regressed_after_last_label_move: true, no_runtime_load_days: 7, used_by_agent_id: '00000000-1111-2222-3333-444444444444' }],
    [{ page: 1, search: 'frontmatter.metadata.owner:support' }],
  ])('accepts %o on the library list', (params) => {
    expect(validateContractedRequestConfig({ url: '/model-hub/skills/', method: 'get', params }).ok).toBe(true);
  });
});
