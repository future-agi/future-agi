import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import PropTypes from 'prop-types';
import axios from 'src/utils/axios';
import { useReviewSubjects } from './review-authoring';

vi.mock('src/utils/axios', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('src/api/contracts/api-surface', () => ({
  apiPath: (path, params = {}) => path.replace(/\{([^}]+)\}/g, (_, key) => encodeURIComponent(params[key])),
  isContractedApiPath: () => true,
  getContractedApiMethods: () => ['get', 'post'],
}));
vi.mock('./review-production', () => ({ loadSkillReview: vi.fn(), loadReleaseInspection: vi.fn() }));
vi.mock('./context-production', () => ({ loadContextReview: vi.fn() }));
vi.mock('src/auth/hooks', () => ({ useAuthContext: () => ({ authenticated: true, user: { id: 'user-a' } }) }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => ({ currentOrganizationId: 'org-a', isReady: true }) }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => ({ currentWorkspaceId: 'ws-a', isReady: true }) }));

const headers = { 'X-Organization-Id': 'org-a', 'X-Workspace-Id': 'ws-a' };
const typed = 'acme-merger-playbook';
const page = { results: [{ id: 'skill-1', name: typed, labels: [] }], count: 1, page: 1, page_size: 25, total_pages: 1 };
let client;
let wrapper;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  wrapper = function Wrapper({ children }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; };
  wrapper.propTypes = { children: PropTypes.node };
});
afterEach(() => { cleanup(); client.clear(); });

it('sends a skill name typed into the release picker only in the body of the library search', async () => {
  axios.post.mockResolvedValue({ data: { status: true, result: page } });
  const { result } = renderHook(() => useReviewSubjects('skill', 1, typed), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(result.current.data).toEqual(page);
  expect(axios.post).toHaveBeenCalledExactlyOnceWith('/model-hub/skills/search/', { page: 1, page_size: 25, search: typed }, { signal: expect.any(AbortSignal), headers });
  // Nothing in a URL: no query params and no GET of the skills list.
  expect(axios.post.mock.lastCall[2]).not.toHaveProperty('params');
  expect(axios.post.mock.lastCall[0]).not.toContain(typed);
  expect(axios.get).not.toHaveBeenCalled();
});

it('keeps agent contexts on their own list route', async () => {
  axios.get.mockResolvedValue({ data: { status: true, result: page } });
  const { result } = renderHook(() => useReviewSubjects('agent_context', 2, 'policy'), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(axios.get).toHaveBeenCalledExactlyOnceWith('/model-hub/skills/contexts/', { params: { page: 2, page_size: 25, search: 'policy' }, signal: expect.any(AbortSignal), headers });
  expect(axios.post).not.toHaveBeenCalled();
});
