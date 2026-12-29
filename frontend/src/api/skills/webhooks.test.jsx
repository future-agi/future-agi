import { createElement } from 'react';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import axios from 'src/utils/axios';
import { useCreateSkillWebhook } from './webhooks';

const state = vi.hoisted(() => ({
  auth: { authenticated: true, loading: false, user: { id: 'admin' } },
  organization: { isReady: true, currentOrganizationId: 'org-a' },
  workspace: { isReady: true, currentWorkspaceId: 'ws-a' },
}));
vi.mock('src/auth/hooks', () => ({ useAuthContext: () => state.auth }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => state.organization }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => state.workspace }));
vi.mock('src/utils/axios', () => ({ default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() } }));
// The generated contract does not list these routes yet; the hook is tested as if it did.
vi.mock('src/api/contracts/api-surface', () => ({
  apiPath: (template, params = {}) => template.replace('{endpoint_id}', params.endpoint_id ?? ''),
  getContractedApiMethods: () => ['get', 'post', 'patch'],
}));

const SECRET = 'whsec_synthetic-cache-secret';
const URL_TOKEN = 'url-token-5d0c';
const KEY = '00000000-0000-4000-8000-000000000001';
const endpoint = {
  id: '00000000-0000-4000-8000-0000000000e1', url_display: 'https://receiver.invalid', url_redacted: true,
  description: '', event_types: ['skill.label.moved'], enabled: true, disabled_at: null, revision: 1,
  secret_hint: 'cret', created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z',
};
let client;
let wrapper;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  wrapper = ({ children }) => createElement(QueryClientProvider, { client }, children);
});
afterEach(() => { cleanup(); client.clear(); });

it('keeps neither the signing secret nor the destination URL in the mutation cache after reset', async () => {
  axios.post.mockResolvedValue({ data: { status: true, result: { endpoint, secret: SECRET, secret_available: true } } });
  const { result, unmount } = renderHook(() => useCreateSkillWebhook(), { wrapper });
  let value;
  await act(async () => {
    value = await result.current.mutateAsync({ url: `https://receiver.invalid/${URL_TOKEN}?t=${URL_TOKEN}`, idempotencyKey: KEY });
  });
  expect(value.secret).toBe(SECRET);
  expect(value.endpoint.urlDisplay).toBe('https://receiver.invalid');
  const [mutation] = client.getMutationCache().getAll();
  expect(mutation.options.gcTime).toBe(0);
  act(() => { result.current.reset(); });
  await waitFor(() => expect(client.getMutationCache().getAll()).toHaveLength(0));
  const cached = JSON.stringify(client.getMutationCache().getAll().map((entry) => entry.state));
  expect(cached).not.toContain(SECRET);
  expect(cached).not.toContain(URL_TOKEN);
  unmount();
});

it('also drops the mutation when the dialog unmounts without a reset', async () => {
  axios.post.mockResolvedValue({ data: { status: true, result: { endpoint, secret: SECRET, secret_available: true } } });
  const { result, unmount } = renderHook(() => useCreateSkillWebhook(), { wrapper });
  await act(async () => { await result.current.mutateAsync({ url: 'https://receiver.invalid/hook', idempotencyKey: KEY }); });
  unmount();
  await waitFor(() => expect(client.getMutationCache().getAll()).toHaveLength(0));
});
