import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import PropTypes from 'prop-types';
import axios from 'src/utils/axios';
import { useSkillV11Query } from './testing';
import { useRollbackLabel } from './rollback';

// The Runtime tab takes its default move from the cached runtime usage read
// (`[skillId, 'runtime', ...]`). These tests use a real query client, so they
// check that a finished rollback actually refetches that read.

vi.mock('src/utils/axios', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('src/api/contracts/api-surface', () => ({
  apiPath: (path, params = {}) => path.replace(/\{([^}]+)\}/g, (_, key) => encodeURIComponent(params[key])),
  isContractedApiPath: () => true,
  getContractedApiMethods: () => ['get', 'post'],
}));
vi.mock('src/auth/hooks', () => ({ useAuthContext: () => ({ authenticated: true, user: { id: 'user-a' } }) }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => ({ currentOrganizationId: 'org-a', isReady: true }) }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => ({ currentWorkspaceId: 'ws-a', isReady: true }) }));

const D1 = `sha256:${'1'.repeat(64)}`;
const PREVIEW = {
  eventId: 'event-1',
  label: 'production',
  path: 'label_move',
  from: { version: 2, versionId: 'v2', digest: `sha256:${'2'.repeat(64)}` },
  to: { version: 1, versionId: 'v1', digest: D1 },
  expectedVersion: 2,
  releaseRevision: 5,
  release: null,
};

let client;
let wrapper;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  wrapper = function Wrapper({ children }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; };
  wrapper.propTypes = { children: PropTypes.node };
});
afterEach(() => { cleanup(); client.clear(); });

function useTab(loads) {
  // The usage read the tab takes its latest move from, and a move card pinned by a link.
  const usage = useSkillV11Query({ parts: ['skill', 'runtime', { window: '7d' }], load: loads.usage });
  const pinned = useSkillV11Query({ parts: ['skill', 'runtimeComparison', { eventId: 'event-1' }], load: loads.pinned });
  const rollback = useRollbackLabel('skill');
  return { usage, pinned, rollback };
}

describe('after a direct rollback', () => {
  it('the default move becomes the rollback itself, and a linked move stays pinned', async () => {
    let latest = 'event-1';
    const loads = {
      usage: vi.fn(async () => ({ move: { eventId: latest } })),
      pinned: vi.fn(async () => ({ eventId: 'event-1' })),
    };
    axios.post.mockImplementation(async () => {
      latest = 'event-2';
      return { data: { result: { path: 'label_move', event_id: 'event-2', label: null } } };
    });
    const { result } = renderHook(() => useTab(loads), { wrapper });
    await waitFor(() => expect(result.current.usage.data?.move.eventId).toBe('event-1'));
    await waitFor(() => expect(result.current.pinned.data?.eventId).toBe('event-1'));
    await act(async () => {
      await result.current.rollback.mutateAsync({ preview: PREVIEW, note: '', recipientIds: [], idempotencyKey: crypto.randomUUID() });
    });
    // No navigation or refocus: the success itself refetches the usage read.
    await waitFor(() => expect(result.current.usage.data?.move.eventId).toBe('event-2'));
    expect(loads.usage).toHaveBeenCalledTimes(2);
    expect(result.current.pinned.data?.eventId).toBe('event-1');
  });

  it('a protected rollback request leaves the usage read alone', async () => {
    const loads = {
      usage: vi.fn(async () => ({ move: { eventId: 'event-1' } })),
      pinned: vi.fn(async () => ({ eventId: 'event-1' })),
    };
    axios.post.mockResolvedValue({ data: { result: { path: 'release_request', request: { id: 'req-1', revision: 0, status: 'pending' } } } });
    const { result } = renderHook(() => useTab(loads), { wrapper });
    await waitFor(() => expect(result.current.usage.data?.move.eventId).toBe('event-1'));
    const preview = { ...PREVIEW, path: 'release_request', release: { packet: {}, fingerprint: `sha256:${'f'.repeat(64)}` } };
    await act(async () => {
      await result.current.rollback.mutateAsync({ preview, note: '', recipientIds: ['reviewer'], idempotencyKey: crypto.randomUUID() });
    });
    expect(loads.usage).toHaveBeenCalledTimes(1);
  });
});
