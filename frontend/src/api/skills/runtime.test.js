import { createElement } from 'react';
import PropTypes from 'prop-types';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import axios from 'src/utils/axios';
import { skillsKeys } from './keys';
import { useExecuteReleaseRequest } from './review-production';
import {
  camelizeRuntime, normalizeMoveWindow, runtimeErrorKind, runtimeWindow,
  useContextComparison, useContextLinkLoads, useContextRuntime, useLatestLoad, useSkillComparison, useSkillRuntime, useRuntimeAgent, useRuntimeFilterValues,
} from './runtime';

const routes = vi.hoisted(() => ({ pending: false }));
vi.mock('src/utils/axios', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('src/auth/hooks', () => ({ useAuthContext: () => ({ authenticated: true, user: { id: 'user-a' } }) }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => ({ currentOrganizationId: 'org-a', isReady: true }) }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => ({ currentWorkspaceId: 'ws-a', isReady: true }) }));
vi.mock('./endpoints', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    runtimeEndpoint: (name, params = {}) => {
      if (routes.pending) {
        const error = new Error('pending');
        error.code = actual.RUNTIME_ROUTE_PENDING;
        throw error;
      }
      return actual.runtimeEndpoint(name, params);
    },
  };
});

const headers = { 'X-Organization-Id': 'org-a', 'X-Workspace-Id': 'ws-a' };
const items = [{ column_id: 'skill.version_id', filter_config: { col_type: 'SKILL', filter_type: 'text', filter_op: 'equals', filter_value: 'v-id' } }];
const wire = {
  coverage: { projects_scanned: 2, projects_with_loads: 1, unreadable_projects: 1, instrumented: true },
  failed_loads: { total: 3, by_error_type: { not_found: 1, integrity: 2 }, links: { 'project-a': { all: { project_id: 'project-a', filters: items } } } },
  rows: [{ version_id: 'v-id', requested_labels: { production: 4 }, requested_versions: { 3: 1 }, failed_requests: { count: 1, rate: 0.1 }, links: { project_id: 'project-a', all: { project_id: 'project-a', filters: items }, eval_failed: { 'config_a': { filters: items } } } }],
  next_cursor: 'cursor-2',
};
const wrapper = (client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })) => {
  function QueryWrapper({ children }) { return createElement(QueryClientProvider, { client }, children); }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
};

beforeEach(() => {
  vi.clearAllMocks();
  routes.pending = false;
  axios.get.mockResolvedValue({ data: { result: wire } });
});

describe('runtime response mapping', () => {
  it('camelCases fields but keeps link items, sources and data-keyed maps verbatim', () => {
    const value = camelizeRuntime(wire);
    expect(value.coverage).toEqual({ projectsScanned: 2, projectsWithLoads: 1, unreadableProjects: 1, instrumented: true });
    expect(value.failedLoads.byErrorType).toEqual({ not_found: 1, integrity: 2 });
    expect(value.failedLoads.links['project-a'].all.filters).toEqual(items);
    expect(value.rows[0].links.project_id).toBe('project-a');
    expect(value.rows[0].links.eval_failed.config_a.filters).toEqual(items);
    expect(value.rows[0].requestedLabels).toEqual({ production: 4 });
    expect(value.rows[0].failedRequests).toEqual({ count: 1, rate: 0.1 });
    expect(value.nextCursor).toBe('cursor-2');
  });

  it.each([
    [{ response: { status: 403, data: { code: 'project_not_readable' } } }, 'denied'],
    // src/utils/axios rejects with the response body and its `statusCode`.
    [{ statusCode: 403 }, 'denied'],
    [{ statusCode: 401 }, 'denied'],
    [{ code: 'runtime_read_unavailable', statusCode: 503 }, 'unavailable'],
    [{ statusCode: 400 }, 'invalid'],
    [{ response: { status: 503, data: { code: 'runtime_read_budget_exceeded' } } }, 'slow'],
    [{ response: { status: 503, data: { code: 'runtime_read_unavailable' } } }, 'unavailable'],
    [{ code: 'runtime_route_pending' }, 'unavailable'],
    [{ response: { status: 400, data: { code: 'invalid_runtime_query' } } }, 'invalid'],
    [new Error('network'), 'error'],
  ])('maps %j to the %s state', (error, kind) => {
    expect(runtimeErrorKind(error)).toBe(kind);
  });

  it('computes windows at read time and bounds the move window to 1 hour–7 days', () => {
    const now = new Date('2026-11-17T12:00:00Z');
    expect(runtimeWindow('24h', now)).toEqual({ from: '2026-11-16T12:00:00.000Z', to: '2026-11-17T12:00:00.000Z' });
    expect(runtimeWindow('nonsense', now).from).toBe('2026-11-10T12:00:00.000Z');
    expect(normalizeMoveWindow('6h')).toBe('6h');
    expect(normalizeMoveWindow('7d')).toBe('7d');
    expect(normalizeMoveWindow('8d')).toBe('24h');
    expect(normalizeMoveWindow('0h')).toBe('24h');
    expect(normalizeMoveWindow('1w')).toBe('24h');
  });
});

describe('runtime hooks', () => {
  it('keeps the exact picker window and tenant scope while advancing a cursor', async () => {
    axios.get.mockResolvedValue({ data: { result: { values: [{ value: '', label: '' }], next_cursor: 'page-2', truncated: false } } });
    const props = { projectId: 'p1', field: 'skill.agent', limit: 1 };
    const { result, rerender } = renderHook((options) => useRuntimeFilterValues(options), { wrapper: wrapper(), initialProps: props });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const first = axios.get.mock.calls[0][1];
    expect(first.headers).toEqual(headers);
    expect(first.params).toMatchObject({ project_id: 'p1', field: 'skill.agent', limit: 1 });
    expect(result.current.data.nextCursor).toBe('page-2');
    rerender({ ...props, cursor: result.current.data.nextCursor });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(axios.get.mock.calls[1][1].params).toEqual({ ...first.params, cursor: 'page-2' });
  });

  it('respects an explicit Observe window for picker values', async () => {
    const bounds = { from: '2026-11-16T00:00:00Z', to: '2026-11-17T00:00:00Z' };
    const { result } = renderHook(() => useRuntimeFilterValues({ projectId: 'p1', field: 'skill.version_id', skillId: 's1', ...bounds }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get.mock.calls[0][1].params).toMatchObject({ ...bounds, skill_id: 's1' });
  });
  it('reads the skill runtime with explicit tenant headers, window, projects and grouping', async () => {
    const { result } = renderHook(() => useSkillRuntime('skill-a', { window: '24h', projectIds: ['p1', 'p2'] }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const [url, config] = axios.get.mock.calls[0];
    expect(url).toBe('/model-hub/skills/usage/');
    expect(config.headers).toEqual(headers);
    expect(config.params).toMatchObject({ project_ids: 'p1,p2', group_by: 'version', resource_id: 'skill-a' });
    expect(new Date(config.params.to) - new Date(config.params.from)).toBe(24 * 3600 * 1000);
    expect(result.current.data.rows[0].versionId).toBe('v-id');
  });

  it('omits project_ids for "every project you can open"', async () => {
    const { result } = renderHook(() => useSkillRuntime('skill-a'), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get.mock.calls[0][1].params).not.toHaveProperty('project_ids');
  });

  it('reads every version unless versions are chosen', async () => {
    const { result } = renderHook(() => useSkillRuntime('skill-a', { window: '30d' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get.mock.calls[0][1].params).not.toHaveProperty('version_ids');
  });

  it('breaks the chosen versions down by file, with a separate read per version set', async () => {
    const files = {
      rows: [{ version_id: 'v-id', traces: 2, loads: 3, file: { ordinal: 1, path: 'references/setup_guide.md' } }],
      summary: { files_read: { loads_with_evidence: 3, unmanaged_reads: 1, dropped_reads: 0, unmatched_entries: 0, malformed_loads: 0 } },
      next_cursor: null,
    };
    axios.get.mockResolvedValue({ data: { result: files } });
    const { result, rerender } = renderHook(({ versionIds }) => useSkillRuntime('skill-a', { groupBy: 'file', versionIds }), { wrapper: wrapper(), initialProps: { versionIds: ['v-id'] } });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const [url, config] = axios.get.mock.calls[0];
    expect(url).toBe('/model-hub/skills/usage/');
    expect(config.params).toMatchObject({ resource_id: 'skill-a', group_by: 'file', version_ids: 'v-id' });
    // File paths are values, so they reach the table exactly as published.
    expect(result.current.data.rows).toEqual([{ versionId: 'v-id', traces: 2, loads: 3, file: { ordinal: 1, path: 'references/setup_guide.md' } }]);
    expect(result.current.data.summary.filesRead).toEqual({ loadsWithEvidence: 3, unmanagedReads: 1, droppedReads: 0, unmatchedEntries: 0, malformedLoads: 0 });
    rerender({ versionIds: ['v-id', 'v-other'] });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(axios.get.mock.calls[1][1].params).toMatchObject({ group_by: 'file', version_ids: 'v-id,v-other' });
  });

  it('names the skill when it lists file picker values', async () => {
    axios.get.mockResolvedValue({ data: { result: { values: [], next_cursor: null, truncated: false } } });
    const { result } = renderHook(() => useRuntimeFilterValues({ projectId: 'project-a', field: 'skill.file', skillId: 'skill-a' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const [url, config] = axios.get.mock.calls[0];
    expect(url).toBe('/model-hub/skills/filter-values/');
    expect(config.params).toMatchObject({ project_id: 'project-a', field: 'skill.file', skill_id: 'skill-a' });
  });

  it('fails with a typed code, and calls nothing, while the route is not served', async () => {
    routes.pending = true;
    const { result } = renderHook(() => useSkillRuntime('skill-a'), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(runtimeErrorKind(result.current.error)).toBe('unavailable');
    expect(axios.get).not.toHaveBeenCalled();
  });

  it('keeps empty agent and service identities instead of widening the query', async () => {
    const { result } = renderHook(() => useRuntimeAgent({ projectId: 'p1', agent: '', service: '' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get.mock.calls[0][1].params).toMatchObject({ project_id: 'p1', agent: '', service: '' });
  });

  it('asks for one move by event id and window', async () => {
    const { result } = renderHook(() => useSkillComparison('skill-a', { eventId: 'event-a', window: '6h' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get.mock.calls[0][1].params).toEqual({ resource_id: 'skill-a', label: 'production', event_id: 'event-a', window: '6h' });
  });

  it('indexes the 7-day link summary by skill id', async () => {
    axios.get.mockResolvedValue({ data: { result: { links_summary: [{ skill_id: 's1', linked_version: 2, traces_7d: 12, loaded_versions: [2] }], loaded_not_linked: [{ skill_id: 's9', name: 'extra', version: 1, traces: 3 }] } } });
    const { result } = renderHook(() => useContextLinkLoads('ctx-a', 'ctx-v2'), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isPending).toBe(false));
    expect(result.current.bySkillId.s1).toEqual({ skillId: 's1', linkedVersion: 2, traces7d: 12, loadedVersions: [2] });
    expect(result.current.loadedNotLinked).toHaveLength(1);
    expect(axios.get.mock.calls[0][1].params).toMatchObject({ context_version_id: 'ctx-v2', resource_id: 'ctx-a', kind: 'agent_context' });
  });

  it('does not read the latest load until Check tracing starts', async () => {
    const { rerender, result } = renderHook((props) => useLatestLoad(props), { wrapper: wrapper(), initialProps: { id: 'skill-a', since: '2026-11-17T12:00:00Z', active: false } });
    expect(axios.get).not.toHaveBeenCalled();
    axios.get.mockResolvedValue({ data: { result: { load: null, fetch: { sdk_version: '0.9.2', tracing_mode: 'on', can_record: false } } } });
    rerender({ id: 'skill-a', since: '2026-11-17T12:00:00Z', active: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith('/model-hub/skills/loads/', expect.objectContaining({ params: { resource_id: 'skill-a', kind: 'skill', since: '2026-11-17T12:00:00Z' }, headers }));
    expect(result.current.data.fetch).toEqual({ sdkVersion: '0.9.2', tracingMode: 'on', canRecord: false });
  });
});

describe('runtime paging boundaries', () => {
  it.each([
    ['skill', useSkillRuntime, 'skill-a'],
    ['context', useContextRuntime, 'context-a'],
    ['comparison', useSkillComparison, 'skill-a'],
    ['context comparison', useContextComparison, 'context-a'],
  ])('keeps the %s bounds unchanged between pages', async (_kind, useRuntime, id) => {
    const { result, rerender } = renderHook(({ cursor }) => useRuntime(id, { cursor }), { initialProps: { cursor: undefined }, wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const first = axios.get.mock.calls.at(-1)[1].params;
    rerender({ cursor: 'page-two' });
    await waitFor(() => expect(axios.get.mock.calls.at(-1)[1].params.cursor).toBe('page-two'));
    expect(axios.get.mock.calls.at(-1)[1].params).toEqual({ ...first, cursor: 'page-two' });
  });

  it('sends a latest-move cursor page with the first page query, not the event id it returned', async () => {
    // The server binds the cursor to the query it came from; adding event_id would reject it.
    axios.get.mockResolvedValue({ data: { result: { ...wire, event_id: 'event-a' } } });
    const { result, rerender } = renderHook(({ cursor }) => useSkillComparison('skill-a', { cursor }), { initialProps: { cursor: undefined }, wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.eventId).toBe('event-a');
    const first = axios.get.mock.calls.at(-1)[1].params;
    rerender({ cursor: result.current.data.nextCursor });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(axios.get.mock.calls.at(-1)[1].params).toEqual({ ...first, cursor: 'cursor-2' });
    expect(axios.get.mock.calls.at(-1)[1].params).not.toHaveProperty('event_id');
  });

  it('reads the latest move again after a label move, on the server clock, without as_of on any page', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const { result, rerender } = renderHook(({ cursor }) => useSkillComparison('skill-a', { label: 'production', cursor }), { initialProps: { cursor: undefined }, wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // Subscribe to data before the refetch, as the header chip does.
    expect(result.current.data).toBeDefined();
    // The prefix a label move invalidates (useSetSkillLabel).
    await act(async () => { await client.invalidateQueries({ queryKey: skillsKeys.v11({ organizationId: 'org-a', workspaceId: 'ws-a', userId: 'user-a' }, 'skill-a', 'runtimeComparison') }); });
    expect(axios.get).toHaveBeenCalledTimes(2);
    axios.get.mock.calls.forEach(([, config]) => {
      expect(config.params).toMatchObject({ resource_id: 'skill-a', label: 'production' });
      expect(config.params).not.toHaveProperty('as_of');
    });
    rerender({ cursor: 'page-two' });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(3));
    expect(axios.get.mock.calls.at(-1)[1].params).toMatchObject({ cursor: 'page-two' });
    expect(axios.get.mock.calls.at(-1)[1].params).not.toHaveProperty('as_of');
  });

  it('reads the latest context release again after an executed release request, on the server clock, without as_of on any page', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } } });
    const { result, rerender } = renderHook(({ cursor }) => useContextComparison('context-a', { cursor }), { initialProps: { cursor: undefined }, wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBeDefined();
    axios.post.mockResolvedValue({ data: { result: { request_id: 'request', revision: 2, decision_id: 'decision', executed_at: '2026-12-02T10:00:00Z', name: 'context', subject_id: 'context-a', subject_kind: 'agent_context', previous_version: 3, currentness_at_action: {}, post_move_state: { label: 'production', version: 4, release_revision: 3, event_id: 'event' } } } });
    const execute = renderHook(() => useExecuteReleaseRequest(), { wrapper: wrapper(client) });
    await act(() => execute.result.current.mutateAsync({ requestId: 'request', revision: 2, expectedFingerprint: 'fingerprint', idempotencyKey: '00000000-0000-4000-8000-000000000001' }));
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    axios.get.mock.calls.forEach(([, config]) => {
      expect(config.params).toMatchObject({ resource_id: 'context-a', kind: 'agent_context' });
      expect(config.params).not.toHaveProperty('as_of');
    });
    rerender({ cursor: 'page-two' });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(3));
    expect(axios.get.mock.calls.at(-1)[1].params).toMatchObject({ cursor: 'page-two' });
    expect(axios.get.mock.calls.at(-1)[1].params).not.toHaveProperty('as_of');
  });

  it.each([
    ['a skill', 'skill', 'context-a'],
    ['another context', 'agent_context', 'context-b'],
  ])('leaves this context comparison alone after executing a release request for %s', async (_subject, kind, subjectId) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } } });
    const { result } = renderHook(() => useContextComparison('context-a'), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    axios.post.mockResolvedValue({ data: { result: { request_id: 'request', revision: 2, decision_id: 'decision', executed_at: '2026-12-02T10:00:00Z', name: 'subject', subject_id: subjectId, subject_kind: kind, previous_version: 3, currentness_at_action: {}, post_move_state: { label: 'production', version: 4, release_revision: 3, event_id: 'event' } } } });
    const execute = renderHook(() => useExecuteReleaseRequest(), { wrapper: wrapper(client) });
    await act(() => execute.result.current.mutateAsync({ requestId: 'request', revision: 2, expectedFingerprint: 'fingerprint', idempotencyKey: '00000000-0000-4000-8000-000000000001' }));
    // Give a would-be refetch the same chance to start as in the positive case.
    await act(() => new Promise((resolve) => { setTimeout(resolve, 50); }));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });
});
