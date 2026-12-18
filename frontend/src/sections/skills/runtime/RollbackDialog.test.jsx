import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { enqueueSnackbar } from 'notistack';
import RollbackDialog from './RollbackDialog';
import { MOVE, V3, V4, failure, renderRuntime, success } from './__tests__/fixtures';

const hooks = vi.hoisted(() => ({ preview: vi.fn(), rollback: vi.fn(), options: vi.fn(), check: vi.fn(), sends: new Map() }));
// The unresolved-send store lives outside the dialog, keyed by the move; this
// stand-in keeps the same contract (read, keep, clear) across remounts.
vi.mock('src/api/skills/rollback', () => ({
  useLabelRollbackPreview: hooks.preview,
  useRollbackLabel: hooks.rollback,
  useCheckRollbackOutcome: hooks.check,
  useRollbackSubmission: (skillId, { label, eventId }) => {
    const key = JSON.stringify([skillId, label, eventId]);
    return { read: () => hooks.sends.get(key) ?? null, keep: (value) => hooks.sends.set(key, value), clear: () => hooks.sends.delete(key) };
  },
}));
vi.mock('src/api/skills/review-authoring', () => ({ useReviewOptions: hooks.options }));
vi.mock('src/components/iconify', () => ({ default: () => null }));
vi.mock('notistack', async (load) => ({ ...(await load()), enqueueSnackbar: vi.fn() }));

const D3 = `sha256:${'3'.repeat(64)}`;
const D4 = `sha256:${'4'.repeat(64)}`;
const PREVIEW = {
  eventId: 'event-1',
  label: 'production',
  isProtected: false,
  path: 'label_move',
  from: { version: 4, versionId: V4, digest: D4 },
  to: { version: 3, versionId: V3, digest: D3 },
  expectedVersion: 4,
  releaseRevision: 7,
  consequence: null,
  canRollback: true,
  reason: null,
  release: null,
};
const PROTECTED = {
  ...PREVIEW,
  isProtected: true,
  path: 'release_request',
  release: { packet: { subject_id: 'skill-a', transition: { label: 'production', version: 3, expected_version: 4 } }, fingerprint: `sha256:${'f'.repeat(64)}` },
};
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const mutation = (overrides = {}) => ({ mutateAsync: vi.fn(), reset: vi.fn(), isPending: false, error: null, ...overrides });
let onClose;
const show = (props = {}) => renderRuntime(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} {...props} />);

beforeEach(() => {
  vi.clearAllMocks();
  hooks.sends.clear();
  onClose = vi.fn();
  hooks.preview.mockReturnValue(success(PREVIEW));
  hooks.rollback.mockReturnValue(mutation());
  hooks.check.mockReturnValue(mutation());
  hooks.options.mockReturnValue({ data: undefined, isLoading: false, error: null, refetch: vi.fn() });
});

// A rollback mutation whose error follows its last call, as React Query's does.
// Each outcome is a result, or `{ fail: error }`.
function liveMutation(outcomes) {
  const state = { error: null };
  const mutateAsync = vi.fn(async () => {
    const next = outcomes.shift();
    if (next?.fail) {
      state.error = next.fail;
      throw next.fail;
    }
    state.error = null;
    return next;
  });
  const reset = vi.fn(() => { state.error = null; });
  hooks.rollback.mockImplementation(() => ({ mutateAsync, reset, isPending: false, error: state.error }));
  return { mutateAsync, reset };
}

// Same for the read-only status check.
function liveCheck(outcomes) {
  const state = { data: undefined, isError: false };
  const mutateAsync = vi.fn(async () => {
    const next = outcomes.shift();
    if (next instanceof Error) {
      state.isError = true;
      throw next;
    }
    state.data = next;
    state.isError = false;
    return next;
  });
  const reset = vi.fn(() => { state.data = undefined; state.isError = false; });
  hooks.check.mockImplementation(() => ({ mutateAsync, reset, isPending: false, data: state.data, isError: state.isError, error: null }));
  return { mutateAsync, reset };
}

// No response arrived: the send may or may not have been applied.
const LOST = { fail: { message: 'timeout of 30000ms exceeded', code: 'ECONNABORTED' } };
afterEach(cleanup);

describe('RollbackDialog', () => {
  it('previews the move it undoes: versions, digests and the live verdict', () => {
    show();
    expect(hooks.preview).toHaveBeenCalledWith('skill-a', { label: 'production', eventId: 'event-1' });
    expect(screen.getByText('Production points to v4. Rolling back points it to v3 again.')).toBeInTheDocument();
    expect(screen.getByText('Now: v4')).toBeInTheDocument();
    expect(screen.getByText('After rollback: v3')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy full v4 digest' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy full v3 digest' })).toBeInTheDocument();
    expect(screen.getByText('Worse so far after the move')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Roll back to v3' })).toBeEnabled();
  });

  it('shows the recorded consequence beside the verdict', () => {
    hooks.preview.mockReturnValue(success({ ...PREVIEW, consequence: { outcome: 'regressed', windowComplete: true } }));
    show();
    expect(screen.getByText('Recorded: worse after the move')).toBeInTheDocument();
  });

  it('rolls an unprotected label back and confirms where it points', async () => {
    const send = mutation({ mutateAsync: vi.fn().mockResolvedValue({ path: 'label_move', eventId: 'event-2' }) });
    hooks.rollback.mockReturnValue(send);
    show();
    fireEvent.change(screen.getByLabelText('Note (optional)'), { target: { value: 'Failed requests rose.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(send.mutateAsync).toHaveBeenCalledWith({ preview: PREVIEW, note: 'Failed requests rose.', recipientIds: [], idempotencyKey: expect.stringMatching(UUID) });
    expect(enqueueSnackbar).toHaveBeenCalledWith('Production now points to v3.', { variant: 'success' });
  });

  it('sends a protected rollback as a request to the chosen reviewer and keeps the label', async () => {
    hooks.preview.mockReturnValue(success(PROTECTED));
    hooks.options.mockReturnValue({ data: { recipients: [{ id: 'reviewer-1', name: 'Sam Rivera' }] }, isLoading: false, error: null, refetch: vi.fn() });
    const send = mutation({ mutateAsync: vi.fn().mockResolvedValue({ path: 'release_request', request: { id: 'req-1', revision: 0, status: 'pending' } }) });
    hooks.rollback.mockReturnValue(send);
    show();
    expect(hooks.options).toHaveBeenLastCalledWith('skill', 'skill-a', V3);
    expect(screen.getByText(/Production is protected\. This sends a rollback request/)).toBeInTheDocument();
    const action = screen.getByRole('button', { name: 'Request rollback to v3' });
    await waitFor(() => expect(action).toBeEnabled());
    fireEvent.click(action);
    await waitFor(() => expect(screen.getByText('Rollback requested from Sam Rivera. Nothing moves until it is approved and released.')).toBeInTheDocument());
    expect(send.mutateAsync).toHaveBeenCalledWith({ preview: PROTECTED, note: '', recipientIds: ['reviewer-1'], idempotencyKey: expect.stringMatching(UUID) });
    expect(screen.getByRole('link', { name: 'Open request' }).getAttribute('href')).toBe('/dashboard/skills/reviews?request=req-1');
    expect(onClose).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it('cannot send a protected rollback without a reviewer', () => {
    hooks.preview.mockReturnValue(success(PROTECTED));
    hooks.options.mockReturnValue({ data: { recipients: [] }, isLoading: false, error: null, refetch: vi.fn() });
    show();
    expect(screen.getByRole('button', { name: 'Request rollback to v3' })).toBeDisabled();
  });

  it('explains why a caller cannot roll back', () => {
    hooks.preview.mockReturnValue(success({ ...PREVIEW, canRollback: false, reason: 'permission_denied' }));
    show();
    expect(screen.getByText("You can't move this label with your current access.")).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Roll back to v3' })).toBeDisabled();
  });

  it('asks for an explicit reload when the label changed', async () => {
    const refetch = vi.fn().mockResolvedValue({});
    hooks.preview.mockReturnValue(success(PREVIEW, { refetch }));
    const send = mutation({ error: { response: { status: 409, data: { code: 'rollback_stale' } } } });
    hooks.rollback.mockReturnValue(send);
    show();
    expect(screen.getByText('This label changed since you opened this. Reload to review where it points now.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Roll back to v3' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await waitFor(() => expect(refetch).toHaveBeenCalled());
    expect(send.reset).toHaveBeenCalled();
  });

  it('never shows or sends a preview whose refetch failed', () => {
    const send = mutation();
    hooks.rollback.mockReturnValue(send);
    hooks.preview.mockReturnValue({ ...failure('rollback_stale', 409), data: PREVIEW, refetch: vi.fn() });
    show();
    expect(screen.queryByText('Now: v4')).toBeNull();
    expect(screen.getByText("Couldn't load this rollback.")).toBeInTheDocument();
    const action = screen.getByRole('button', { name: 'Roll back to v3' });
    expect(action).toBeDisabled();
    fireEvent.click(action);
    expect(send.mutateAsync).not.toHaveBeenCalled();
  });

  it('keeps other failures on the operation feedback with a way forward', () => {
    hooks.rollback.mockReturnValue(mutation({ error: { response: { status: 403, data: { code: 'permission_denied' } } } }));
    show();
    expect(screen.getByRole('alert')).toHaveTextContent('You no longer have permission to roll back this label.');
  });

  it('shows a preview failure with Retry', () => {
    const preview = { ...failure('rollback_stale', 409), refetch: vi.fn() };
    hooks.preview.mockReturnValue(preview);
    show();
    expect(screen.getByText("Couldn't load this rollback.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(preview.refetch).toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Roll back to v3' })).toBeDisabled();
  });

  it('checks a lost direct move by reading, and confirms it when the label moved', async () => {
    const send = liveMutation([LOST]);
    const check = liveCheck([{ state: 'applied', eventId: 'event-2' }]);
    const view = show();
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Check status' })).toBeInTheDocument());
    // While the outcome is unknown the main action cannot send again.
    expect(screen.getByRole('button', { name: 'Roll back to v3' })).toBeDisabled();
    // The move did land, so a refetch of the preview now fails as stale.
    hooks.preview.mockReturnValue({ ...failure('rollback_stale', 409), refetch: vi.fn() });
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    fireEvent.click(screen.getByRole('button', { name: 'Check status' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(send.mutateAsync).toHaveBeenCalledTimes(1);
    expect(check.mutateAsync).toHaveBeenCalledWith(send.mutateAsync.mock.calls[0][0]);
    expect(enqueueSnackbar).toHaveBeenCalledWith('Production now points to v3.', { variant: 'success' });
  });

  it('offers an explicit second send of the same body only after the check finds nothing', async () => {
    const send = liveMutation([LOST, { path: 'label_move', eventId: 'event-2' }]);
    liveCheck([{ state: 'not_applied' }]);
    show();
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Check status' })).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Check status' }));
    await waitFor(() => expect(screen.getByText("The label didn't move. You can roll it back again.")).toBeInTheDocument());
    expect(send.mutateAsync).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Roll back again' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(send.mutateAsync).toHaveBeenCalledTimes(2);
    expect(send.mutateAsync.mock.calls[1][0]).toBe(send.mutateAsync.mock.calls[0][0]);
  });

  it('keeps the protected key and body through a refetch and finds the request by reading', async () => {
    hooks.preview.mockReturnValue(success(PROTECTED));
    hooks.options.mockReturnValue({ data: { recipients: [{ id: 'reviewer-1', name: 'Sam Rivera' }] }, isLoading: false, error: null, refetch: vi.fn() });
    const send = liveMutation([LOST]);
    const check = liveCheck([{ state: 'requested', request: { id: 'req-1', revision: 0, status: 'pending' } }]);
    const view = show();
    const action = screen.getByRole('button', { name: 'Request rollback to v3' });
    await waitFor(() => expect(action).toBeEnabled());
    fireEvent.click(action);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Check status' })).toBeInTheDocument());
    // A focus refetch brings a newly recorded consequence: nothing is re-keyed or re-sent.
    hooks.preview.mockReturnValue(success({ ...PROTECTED, consequence: { outcome: 'regressed', windowComplete: true } }));
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    fireEvent.click(screen.getByRole('button', { name: 'Check status' }));
    await waitFor(() => expect(screen.getByText('Rollback requested from Sam Rivera. Nothing moves until it is approved and released.')).toBeInTheDocument());
    expect(send.mutateAsync).toHaveBeenCalledTimes(1);
    const [sent] = send.mutateAsync.mock.calls[0];
    expect(check.mutateAsync).toHaveBeenCalledWith(sent);
    expect(sent.idempotencyKey).toMatch(UUID);
    expect(screen.getByRole('link', { name: 'Open request' }).getAttribute('href')).toBe('/dashboard/skills/reviews?request=req-1');
  });

  it('resends a protected request with the same key when no request was found', async () => {
    hooks.preview.mockReturnValue(success(PROTECTED));
    hooks.options.mockReturnValue({ data: { recipients: [{ id: 'reviewer-1', name: 'Sam Rivera' }] }, isLoading: false, error: null, refetch: vi.fn() });
    const send = liveMutation([LOST, { path: 'release_request', request: { id: 'req-1', revision: 0, status: 'pending' } }]);
    liveCheck([{ state: 'not_found' }]);
    show();
    const action = screen.getByRole('button', { name: 'Request rollback to v3' });
    await waitFor(() => expect(action).toBeEnabled());
    fireEvent.click(action);
    fireEvent.click(await screen.findByRole('button', { name: 'Check status' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Send again' }));
    await waitFor(() => expect(send.mutateAsync).toHaveBeenCalledTimes(2));
    const [first, second] = send.mutateAsync.mock.calls.map(([input]) => input);
    expect(second).toBe(first);
    expect(second.idempotencyKey).toBe(first.idempotencyKey);
  });

  it('blocks sending when a refetch changes the reviewed rollback, until it is reviewed again', async () => {
    const send = mutation({ mutateAsync: vi.fn().mockResolvedValue({ path: 'label_move', eventId: 'event-9' }) });
    hooks.rollback.mockReturnValue(send);
    const view = show();
    fireEvent.change(screen.getByLabelText('Note (optional)'), { target: { value: 'Failed requests rose.' } });
    const moved = { ...PREVIEW, releaseRevision: 8, from: { version: 5, versionId: 'v5', digest: `sha256:${'5'.repeat(64)}` }, expectedVersion: 5 };
    hooks.preview.mockReturnValue(success(moved));
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    // Still showing what was reviewed, with sending blocked.
    expect(screen.getByText('Now: v4')).toBeInTheDocument();
    expect(screen.getByText('This rollback changed since you reviewed it. Review the new version before sending it.')).toBeInTheDocument();
    const action = screen.getByRole('button', { name: 'Roll back to v3' });
    expect(action).toBeDisabled();
    fireEvent.click(action);
    expect(send.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    await waitFor(() => expect(screen.getByText('Now: v5')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await waitFor(() => expect(send.mutateAsync).toHaveBeenCalled());
    expect(send.mutateAsync.mock.calls[0][0].preview).toBe(moved);
  });

  it('resumes a lost protected send after the dialog is closed and reopened, so only one request exists', async () => {
    hooks.preview.mockReturnValue(success(PROTECTED));
    hooks.options.mockReturnValue({ data: { recipients: [{ id: 'reviewer-1', name: 'Sam Rivera' }] }, isLoading: false, error: null, refetch: vi.fn() });
    // A stand-in server: every send commits, and a repeated key returns the
    // request that key created. The first response is lost on the way back.
    const requests = new Map();
    const state = { error: null };
    const mutateAsync = vi.fn(async (input) => {
      if (!requests.has(input.idempotencyKey)) requests.set(input.idempotencyKey, { id: `req-${requests.size + 1}`, revision: 0, status: 'pending' });
      if (mutateAsync.mock.calls.length === 1) {
        state.error = LOST.fail;
        throw LOST.fail;
      }
      state.error = null;
      return { path: 'release_request', request: requests.get(input.idempotencyKey) };
    });
    hooks.rollback.mockImplementation(() => ({ mutateAsync, reset: vi.fn(() => { state.error = null; }), isPending: false, error: state.error }));
    // The status read ran before the first send's commit was visible.
    liveCheck([{ state: 'not_found' }]);
    const first = show();
    const action = screen.getByRole('button', { name: 'Request rollback to v3' });
    await waitFor(() => expect(action).toBeEnabled());
    fireEvent.click(action);
    await screen.findByRole('button', { name: 'Check status' });
    // Cancel closes the dialog while the outcome is still unknown.
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).toHaveBeenCalled();
    first.unmount();
    // The reopened dialog has a fresh mutation with no error of its own.
    state.error = null;
    show();
    // It resumes the unknown send instead of offering a fresh one.
    expect(screen.getByRole('button', { name: 'Request rollback to v3' })).toBeDisabled();
    fireEvent.click(await screen.findByRole('button', { name: 'Check status' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Send again' }));
    await screen.findByText('Rollback requested from Sam Rivera. Nothing moves until it is approved and released.');
    expect(mutateAsync).toHaveBeenCalledTimes(2);
    const [[firstSend], [secondSend]] = mutateAsync.mock.calls;
    expect(secondSend.idempotencyKey).toBe(firstSend.idempotencyKey);
    expect(requests.size).toBe(1);
    expect(screen.getByRole('link', { name: 'Open request' }).getAttribute('href')).toBe('/dashboard/skills/reviews?request=req-1');
    // A settled send is forgotten: the next opening starts fresh.
    expect(hooks.sends.size).toBe(0);
  });

  it('keeps the key through a focus refetch while a send is in flight, and blocks resending the stale body', async () => {
    const state = { pending: false, error: null };
    let reject;
    const mutateAsync = vi.fn(() => new Promise((_resolve, fail) => { reject = fail; }));
    const reset = vi.fn(() => { state.error = null; });
    hooks.rollback.mockImplementation(() => ({ mutateAsync, reset, isPending: state.pending, error: state.error }));
    const check = liveCheck([{ state: 'not_applied' }]);
    const view = show();
    state.pending = true;
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    // A focus refetch brings a changed preview while the POST is in flight.
    hooks.preview.mockReturnValue(success({ ...PREVIEW, releaseRevision: 8 }));
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    expect(screen.getByText('This rollback changed since you reviewed it. Check the status of your last send first.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Review changes' })).toBeNull();
    expect(reset).not.toHaveBeenCalled();
    // The response is lost: still no reset, only a status read.
    state.pending = false;
    state.error = LOST.fail;
    reject(LOST.fail);
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    expect(screen.queryByRole('button', { name: 'Review changes' })).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: 'Check status' }));
    expect(check.mutateAsync).toHaveBeenCalledWith(mutateAsync.mock.calls[0][0]);
    // Not applied, but the preview changed: the old body is not sent again.
    const again = await screen.findByRole('button', { name: 'Roll back again' });
    expect(again).toBeDisabled();
    fireEvent.click(again);
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Review changes' })).toBeInTheDocument();
  });

  it('hides Retry after a known pre-send failure once the preview changed, until it is reviewed', async () => {
    const send = liveMutation([{ fail: { code: 'retryable_transport', requestSent: false, message: 'Network Error' } }, { path: 'label_move', eventId: 'event-2' }]);
    const view = show();
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await screen.findByRole('button', { name: 'Retry' });
    const moved = { ...PREVIEW, releaseRevision: 8 };
    hooks.preview.mockReturnValue(success(moved));
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    // Nothing was sent, so the change can be reviewed; that starts a new send.
    fireEvent.click(screen.getByRole('button', { name: 'Review changes' }));
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [[first], [second]] = send.mutateAsync.mock.calls;
    expect(second.preview).toBe(moved);
    expect(second.idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it('hides Retry while the preview cannot be read', async () => {
    liveMutation([{ fail: { code: 'retryable_transport', requestSent: false, message: 'Network Error' } }]);
    const view = show();
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    await screen.findByRole('button', { name: 'Retry' });
    hooks.preview.mockReturnValue({ ...failure('runtime_read_unavailable', 503), data: PREVIEW, refetch: vi.fn() });
    view.update(<RollbackDialog open onClose={onClose} skillId="skill-a" move={MOVE} />);
    // The only Retry left is the preview's own.
    expect(screen.getAllByRole('button', { name: 'Retry' })).toHaveLength(1);
    expect(screen.getByText("Couldn't load this rollback.")).toBeInTheDocument();
  });

  it('offers no note on a protected rollback, which a release request cannot keep', () => {
    hooks.preview.mockReturnValue(success(PROTECTED));
    show();
    expect(screen.queryByLabelText('Note (optional)')).toBeNull();
  });

  it('renders nothing while closed', () => {
    renderRuntime(<RollbackDialog open={false} onClose={onClose} skillId="skill-a" move={MOVE} />);
    expect(hooks.preview).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
