import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import {
  checkRollbackOutcome, clearRollbackSubmissions, mapRollbackPreview, rollbackInput, useCheckRollbackOutcome, useLabelRollbackPreview,
  useRollbackLabel, useRollbackSubmission,
} from './rollback';

const mocks = vi.hoisted(() => ({
  post: vi.fn(), get: vi.fn(), available: vi.fn(), methods: vi.fn(),
  scope: { organizationId: 'org-a', workspaceId: 'ws-a', userId: 'user-a' },
}));
vi.mock('src/utils/axios', () => ({ default: { post: mocks.post, get: mocks.get } }));
vi.mock('src/api/contracts/api-surface', async (load) => ({
  ...(await load()),
  getContractedApiMethods: mocks.methods,
  apiPath: (template, params = {}) => template.replace(/\{([^}]+)\}/g, (_, key) => params[key]),
}));
vi.mock('./testing', () => ({
  useSkillV11Query: (options) => options,
  useSkillV11Mutation: (options) => options,
  useSkillV11Scope: () => ({ scope: mocks.scope }),
  skillV11Result: (response) => response.data.result,
  idempotencyHeaders: (key) => ({ 'Idempotency-Key': key }),
}));
vi.mock('./endpoints', () => ({
  labelRollbackAvailable: mocks.available,
  labelRollbackEndpoint: (skillId, label) => `/model-hub/skills/${skillId}/labels/${label}/rollback/`,
  // Contracted only while `mocks.methods` lists GET, like the real guard.
  labelRollbackReceiptEndpoint: (skillId, label, key) => {
    if (!mocks.methods().includes('get')) {
      const error = new Error('Rollback status checks are not available on this server yet.');
      error.code = 'label_rollback_pending';
      throw error;
    }
    return `/model-hub/skills/${skillId}/labels/${label}/rollback/receipts/${key}/`;
  },
}));

const D1 = `sha256:${'1'.repeat(64)}`;
const D2 = `sha256:${'2'.repeat(64)}`;
const WIRE = {
  event_id: 'event-1',
  label: 'production',
  is_protected: true,
  path: 'release_request',
  from: { version: 2, version_id: 'v2', digest: D2 },
  to: { version: 1, version_id: 'v1', digest: D1 },
  expected_version: 2,
  release_revision: 5,
  consequence: {
    outcome: 'regressed',
    verdict: 'worse',
    window_hours: 24,
    window_complete: true,
    trigger: null,
    evidence: { before_traces: 40, after_traces: 35, agents: 2, truncated: false },
    evaluated_at: '2026-11-18T06:00:00Z',
  },
  can_rollback: true,
  reason: null,
  release: {
    packet: { subject_id: 'skill', candidate_version_id: 'v1', transition: { label: 'production', version: 1, expected_version: 2 } },
    fingerprint: `sha256:${'f'.repeat(64)}`,
  },
};
const KEY = '11111111-1111-4111-8111-111111111111';
const config = { headers: { 'X-Workspace-Id': 'ws' } };

beforeEach(() => {
  mocks.post.mockReset();
  mocks.get.mockReset();
  mocks.available.mockReturnValue(true);
  mocks.methods.mockReturnValue(['get']);
});

describe('label rollback client', () => {
  it('maps the preview and keeps the review packet in its wire form', () => {
    const preview = mapRollbackPreview(WIRE);
    expect(preview).toMatchObject({
      eventId: 'event-1',
      path: 'release_request',
      isProtected: true,
      from: { version: 2, versionId: 'v2', digest: D2 },
      to: { version: 1, versionId: 'v1', digest: D1 },
      expectedVersion: 2,
      releaseRevision: 5,
      canRollback: true,
      consequence: { outcome: 'regressed', windowComplete: true, evidence: { beforeTraces: 40, agents: 2 } },
    });
    expect(preview.release.packet).toBe(WIRE.release.packet);
    expect(preview.release.packet.transition.expected_version).toBe(2);
  });

  it('reads one preview per label move and only from a server that serves the route', () => {
    const query = useLabelRollbackPreview('skill', { label: 'production', eventId: 'event-1' });
    expect(query.parts).toEqual(['skill', 'labelRollback', 'production', 'event-1']);
    expect(query.params).toEqual({ event_id: 'event-1' });
    expect(query.url()).toBe('/model-hub/skills/skill/labels/production/rollback/');
    expect(query.enabled).toBe(true);
    expect(useLabelRollbackPreview('skill', { label: 'production' }).enabled).toBe(false);
    mocks.available.mockReturnValue(false);
    expect(useLabelRollbackPreview('skill', { label: 'production', eventId: 'event-1' }).enabled).toBe(false);
  });

  it('builds the compare-and-swap body, adding the packet only for a request', () => {
    const move = mapRollbackPreview({ ...WIRE, path: 'label_move', is_protected: false, release: null });
    expect(rollbackInput(move, { note: '  Reverting.  ' })).toEqual({
      event_id: 'event-1',
      expected_version: 2,
      expected_release_revision: 5,
      expected_digest: D1,
      note: 'Reverting.',
    });
    // A release request keeps no note, so none is sent for one.
    expect(rollbackInput(mapRollbackPreview(WIRE), { note: 'Reverting.', recipientIds: ['reviewer'] })).toEqual({
      event_id: 'event-1',
      expected_version: 2,
      expected_release_revision: 5,
      expected_digest: D1,
      packet: WIRE.release.packet,
      expected_fingerprint: WIRE.release.fingerprint,
      recipient_ids: ['reviewer'],
    });
  });

  it('sends a label move with its key, so a retry and a status read find this move', async () => {
    mocks.post.mockResolvedValue({ data: { result: { path: 'label_move', event_id: 'event-2', label: { name: 'production', version: 1 } } } });
    const preview = mapRollbackPreview({ ...WIRE, path: 'label_move', release: null });
    const result = await useRollbackLabel('skill').send({ preview, note: '', recipientIds: [], idempotencyKey: KEY }, config);
    const [url, body, options] = mocks.post.mock.calls[0];
    expect(url).toBe('/model-hub/skills/skill/labels/production/rollback/');
    expect(body).not.toHaveProperty('packet');
    expect(options.headers).toEqual({ ...config.headers, 'Idempotency-Key': KEY });
    expect(result).toMatchObject({ path: 'label_move', eventId: 'event-2', request: null });
  });

  it('maps an exact replay of a label move, which names the move but not the label', () => {
    mocks.post.mockResolvedValue({ data: { result: { path: 'label_move', event_id: 'event-2' } } });
    return useRollbackLabel('skill')
      .send({ preview: mapRollbackPreview({ ...WIRE, path: 'label_move', release: null }), note: '', recipientIds: [], idempotencyKey: KEY }, config)
      .then((result) => expect(result).toEqual({ path: 'label_move', label: null, eventId: 'event-2', request: null }));
  });

  it('sends a protected rollback with the reviewed key and refreshes review lists', async () => {
    mocks.post.mockResolvedValue({ data: { result: { path: 'release_request', request: { id: 'req-1', revision: 0, status: 'pending' } } } });
    const hook = useRollbackLabel('skill');
    const result = await hook.send({ preview: mapRollbackPreview(WIRE), note: '', recipientIds: ['reviewer'], idempotencyKey: KEY }, config);
    expect(mocks.post.mock.calls[0][2].headers).toEqual({ ...config.headers, 'Idempotency-Key': KEY });
    expect(mocks.post.mock.calls[0][1].packet).toBe(WIRE.release.packet);
    expect(result).toEqual({ path: 'release_request', label: null, eventId: null, request: { id: 'req-1', revision: 0, status: 'pending' } });
    expect(hook.invalidate(result)).toEqual(expect.arrayContaining([['skill', 'labelRollback'], ['skill', 'runtimeComparison'], ['review-inbox'], ['release-request']]));
    expect(hook.invalidate({ path: 'label_move' })).not.toContainEqual(['review-inbox']);
    expect(hook.invalidate(result)).not.toContainEqual(['skill', 'runtime']);
  });

  it('refreshes the runtime tab after a direct move, so its latest move is the rollback', () => {
    const invalidated = useRollbackLabel('skill').invalidate({ path: 'label_move' });
    expect(invalidated).toEqual(expect.arrayContaining([['skill', 'runtime'], ['skill', 'runtimeComparison'], ['skill', 'runtimeSeries']]));
  });

  it('refreshes the preview and labels after a stale rollback, and nothing else on other errors', () => {
    const hook = useRollbackLabel('skill');
    ['rollback_stale', 'review_stale', 'label_conflict', 'release_conflict'].forEach((code) => {
      expect(hook.refreshOnError({ response: { data: { code } } })).toContainEqual(['skill', 'labelRollback']);
    });
    expect(hook.refreshOnError({ response: { data: { code: 'permission_denied' } } })).toEqual([]);
  });
});

describe('checking an unconfirmed rollback', () => {
  const direct = { preview: mapRollbackPreview({ ...WIRE, path: 'label_move', is_protected: false, release: null }), note: '', recipientIds: [], idempotencyKey: KEY };
  const request = { preview: mapRollbackPreview(WIRE), note: '', recipientIds: ['reviewer'], idempotencyKey: KEY };
  const RECEIPT = `/model-hub/skills/skill/labels/production/rollback/receipts/${KEY}/`;
  const missing = { response: { status: 404, data: { code: 'rollback_receipt_not_found' } } };

  it('reads only the receipt recorded under this send\'s key', async () => {
    mocks.get.mockResolvedValue({ data: { result: { path: 'label_move', operation_key: KEY, rolled_back_event_id: 'event-1', event_id: 'event-2' } } });
    expect(await checkRollbackOutcome('skill', direct, config)).toEqual({ state: 'applied', eventId: 'event-2' });
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledWith(RECEIPT, config);
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it('never takes another person\'s identical move for this send', async () => {
    // Someone else moved production from v2 to v1 by hand: the label is at
    // the target, but no receipt exists under this key.
    mocks.get.mockRejectedValue(missing);
    expect(await checkRollbackOutcome('skill', direct, config)).toEqual({ state: 'not_applied' });
    expect(mocks.get.mock.calls.map(([url]) => url)).toEqual([RECEIPT]);
  });

  it('returns the request this key created, with its reviewers, never an earlier lookalike', async () => {
    mocks.get.mockResolvedValue({
      data: { result: { path: 'release_request', operation_key: KEY, rolled_back_event_id: 'event-1', request: { id: 'req-2', revision: 0, status: 'pending' }, recipient_ids: ['reviewer'] } },
    });
    expect(await checkRollbackOutcome('skill', request, config)).toEqual({
      state: 'requested',
      request: { id: 'req-2', revision: 0, status: 'pending' },
      recipientIds: ['reviewer'],
    });
    expect(mocks.get.mock.calls.map(([url]) => url)).toEqual([RECEIPT]);
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it('reports an unrecorded protected request without sending one', async () => {
    // An earlier request for the same packet, sent to another reviewer under
    // another key, is not looked up at all.
    mocks.get.mockRejectedValue(missing);
    expect(await checkRollbackOutcome('skill', request, config)).toEqual({ state: 'not_found' });
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it('lets any other read failure stay inconclusive', async () => {
    mocks.get.mockRejectedValue({ response: { status: 503, data: { code: 'unavailable' } } });
    await expect(checkRollbackOutcome('skill', request, config)).rejects.toMatchObject({ response: { status: 503 } });
    mocks.methods.mockReturnValue([]);
    await expect(checkRollbackOutcome('skill', request, config)).rejects.toMatchObject({ code: 'label_rollback_pending' });
  });

  it('refreshes what a send would only when the check found it', () => {
    const hook = useCheckRollbackOutcome('skill');
    expect(hook.invalidate({ state: 'applied' })).toContainEqual(['skill', 'runtime']);
    expect(hook.invalidate({ state: 'requested' })).toContainEqual(['review-inbox']);
    expect(hook.invalidate({ state: 'not_applied' })).toEqual([]);
  });
});

describe('unresolved sends outside the dialog', () => {
  beforeEach(() => {
    clearRollbackSubmissions();
    mocks.scope = { organizationId: 'org-a', workspaceId: 'ws-a', userId: 'user-a' };
  });

  it('keeps one send per principal, workspace and move until it is cleared', () => {
    const sent = { idempotencyKey: KEY };
    const first = renderHook(() => useRollbackSubmission('skill', { label: 'production', eventId: 'event-1' }));
    first.result.current.keep(sent);
    first.unmount();
    // A new dialog for the same move resumes it.
    const again = renderHook(() => useRollbackSubmission('skill', { label: 'production', eventId: 'event-1' }));
    expect(again.result.current.read()).toBe(sent);
    // Another move, label, workspace or user does not see it.
    expect(renderHook(() => useRollbackSubmission('skill', { label: 'production', eventId: 'event-9' })).result.current.read()).toBeNull();
    expect(renderHook(() => useRollbackSubmission('skill', { label: 'canary', eventId: 'event-1' })).result.current.read()).toBeNull();
    mocks.scope = { ...mocks.scope, workspaceId: 'ws-b' };
    expect(renderHook(() => useRollbackSubmission('skill', { label: 'production', eventId: 'event-1' })).result.current.read()).toBeNull();
    mocks.scope = { organizationId: 'org-a', workspaceId: 'ws-a', userId: 'user-b' };
    expect(renderHook(() => useRollbackSubmission('skill', { label: 'production', eventId: 'event-1' })).result.current.read()).toBeNull();
    mocks.scope = { organizationId: 'org-a', workspaceId: 'ws-a', userId: 'user-a' };
    again.result.current.clear();
    expect(renderHook(() => useRollbackSubmission('skill', { label: 'production', eventId: 'event-1' })).result.current.read()).toBeNull();
  });
});

describe('rollback route guard', () => {
  // The shipped contract must list the routes: an integrated build whose
  // contract lacks them would silently fall back to the Versions tab. This is
  // red until `yarn contracts:generate` runs against the backend that serves
  // them, which makes that regeneration a prerequisite for integration.
  it('is listed by the generated contract for preview, send and status', async () => {
    const actual = await vi.importActual('./endpoints');
    const { getContractedApiMethods } = await vi.importActual('src/api/contracts/api-surface');
    expect(getContractedApiMethods('/model-hub/skills/{skill_id}/labels/{label}/rollback/')).toEqual(expect.arrayContaining(['get', 'post']));
    expect(getContractedApiMethods('/model-hub/skills/{skill_id}/labels/{label}/rollback/receipts/{operation_key}/')).toEqual(expect.arrayContaining(['get']));
    expect(actual.labelRollbackAvailable()).toBe(true);
    expect(actual.labelRollbackReceiptAvailable()).toBe(true);
    expect(actual.labelRollbackEndpoint('skill-id', 'production')).toBe('/model-hub/skills/skill-id/labels/production/rollback/');
    expect(actual.labelRollbackReceiptEndpoint('skill-id', 'canary', 'key-1')).toBe('/model-hub/skills/skill-id/labels/canary/rollback/receipts/key-1/');
  });
});
