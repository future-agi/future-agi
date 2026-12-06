vi.mock('./useDraftChecks', () => ({ default: () => ({ current: true, pending: false, checks: { summary: { errors: 0, warnings: 0 }, items: [] } }) }));
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import SkillEditorSession from './SkillEditorSession';

vi.mock('src/api/skills/context-skill-inventory', () => ({ useLinkedSkillUpstream: () => ({}) }));

const legacy = vi.hoisted(() => ({ save: vi.fn(), discard: vi.fn() }));
vi.mock('src/api/skills', () => ({ useSaveSkillDraft: () => ({ mutateAsync: legacy.save }), useDiscardSkillDraft: () => ({ mutateAsync: legacy.discard }), getSkillErrorCode: (error) => error.code, useSkillsLimits: () => ({ data: undefined }) }));
vi.mock('src/api/skills/testing', () => ({ useSkillV11Scope: () => ({ identity: 'org:workspace:user:context', enabled: true }), useSkillTestingOptions: () => ({ data: { assistEnabled: false } }) }));
const checkpoints = vi.hoisted(() => ({ list: null, remove: null, refetch: null, checkpoint: null, rows: [] }));
vi.mock('src/api/skills/r3-intake', () => ({
  useCheckpointDraft: () => ({ mutateAsync: checkpoints.checkpoint }),
  useDraftCheckpoints: (...args) => { checkpoints.list(...args); return { data: { results: checkpoints.rows, count: checkpoints.rows.length }, isError: false, isFetching: false, refetch: checkpoints.refetch }; },
  useDeleteDraftCheckpoint: (...args) => ({ mutateAsync: (input) => checkpoints.remove(args, input) }),
}));
vi.mock('./SkillFileEditor', () => ({ default: ({ file, readOnly, onChange }) => <textarea aria-label="Context file source" value={file.content} readOnly={readOnly} onChange={(event) => onChange(event.target.value)} /> }));
vi.mock('./SkillDocumentEditor', () => ({ default: ({ file, readOnly, onChange }) => <textarea aria-label="Skill document" value={file.content} readOnly={readOnly} onChange={(event) => onChange(event.target.value)} /> }));
vi.mock('./PublishDialog', () => ({ default: () => null }));
vi.mock('../tests/EditorTestsPanel', () => ({ default: () => null }));
vi.mock('../assist/AssistPanel', () => ({ default: () => null }));
vi.mock('./DraftChecksPanel', () => ({ default: () => null }));
vi.mock('src/sections/skills/components/FileTree', () => ({ default: ({ files, onSelect }) => <nav>{files.map((file) => <button key={file.path} onClick={() => onSelect(file.path)}>{file.path}</button>)}</nav> }));

const digest = `sha256:${'a'.repeat(64)}`;
const recovery = `sha256:${'b'.repeat(64)}`;
const future = '2099-01-01T00:00:00Z';
const contextDraft = { revision: 4, baseVersion: 2, expectedHeadVersion: 2, files: [{ path: 'AGENTS.md', content: 'Standing policy' }], note: '', description: 'Purpose', contextSpec: { description: 'Purpose', links: [] }, resolvedLock: { schema: 1, links: [] }, digest, recoveryDigest: recovery };
const capError = () => Object.assign(new Error('The 20 retained checkpoints are full. Save or delete a checkpoint to continue.'), { statusCode: 429, code: 'context_rate_limited' });
const region = () => screen.queryByRole('region', { name: 'Recovery checkpoints' });

function mountContext(saveDraft) {
  const resourceApi = {
    saveDraft,
    saveInput: (draft, revision) => ({ revision, baseVersion: draft.baseVersion, files: draft.files, note: draft.note, description: draft.description }),
    discardDraft: vi.fn(), checkpointDraft: vi.fn(),
  };
  render(<MemoryRouter><SkillEditorSession kind="agent_context" scopeKey="org:workspace:user:context" skill={{ id: 'context', name: 'refund-context', latestVersion: 2 }} initialDraft={contextDraft} resourceApi={resourceApi} refetchDraft={vi.fn()} onReview={vi.fn()} /></MemoryRouter>);
  return resourceApi;
}
async function hitCapInContext(saveDraft) {
  mountContext(saveDraft);
  expect(region()).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Context file source'), { target: { value: 'Edited policy' } });
  fireEvent.click(screen.getByRole('button', { name: 'Continue to publish' }));
  return screen.findByRole('region', { name: 'Recovery checkpoints' });
}

beforeEach(() => {
  vi.clearAllMocks();
  Object.assign(checkpoints, { list: vi.fn(), remove: vi.fn(), refetch: vi.fn(), checkpoint: vi.fn() });
  checkpoints.rows = [
    { id: 'older', draftRevision: 2, reason: 'deletion', digest, expiresAt: future, payloadExpired: false },
    { id: 'cleared', draftRevision: 1, reason: 'manual', digest, expiresAt: future, payloadExpired: true },
  ];
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

it('shows the author\'s checkpoints with Delete when a context save hits the cap', async () => {
  const saveDraft = vi.fn().mockRejectedValue(capError());
  const panel = await hitCapInContext(saveDraft);
  expect(checkpoints.list).toHaveBeenCalledWith('agent_context', 'context', { pageSize: 100 });
  expect(within(panel).getByText(/checkpoints are full/)).toBeVisible();
  expect(within(panel).getByText(/r2 · deletion/)).toBeVisible();
  expect(within(panel).getByRole('button', { name: 'Delete checkpoint r2 deletion' })).toBeEnabled();
  // A cleared payload is neither deletable nor restorable here.
  expect(within(panel).queryByText(/r1 · manual/)).not.toBeInTheDocument();
  expect(within(panel).queryByRole('button', { name: /Restore/ })).not.toBeInTheDocument();
});

it('does nothing when the delete confirmation is cancelled', async () => {
  const saveDraft = vi.fn().mockRejectedValue(capError());
  const panel = await hitCapInContext(saveDraft);
  fireEvent.click(within(panel).getByRole('button', { name: 'Delete checkpoint r2 deletion' }));
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText(/cannot be restored afterwards/)).toBeVisible();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  expect(checkpoints.remove).not.toHaveBeenCalled();
  expect(screen.getByText(/r2 · deletion/)).toBeVisible();
  expect(saveDraft).toHaveBeenCalledOnce();
});

it('deletes after confirmation, refreshes the list and leaves the retry to the author', async () => {
  const saveDraft = vi.fn().mockRejectedValue(capError());
  checkpoints.remove.mockImplementation(async (_, input) => {
    checkpoints.rows = checkpoints.rows.filter((row) => row.id !== input.checkpointId);
    return { checkpointId: input.checkpointId, deleted: true };
  });
  const panel = await hitCapInContext(saveDraft);
  fireEvent.click(within(panel).getByRole('button', { name: 'Delete checkpoint r2 deletion' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete checkpoint' }));
  // While it fades out, the closing dialog still names the chosen checkpoint.
  const closing = screen.getByRole('dialog', { hidden: true });
  expect(closing).toHaveTextContent('Delete the r2 deletion checkpoint?');
  expect(closing).not.toHaveTextContent('undefined');
  // Until the confirmation finishes closing, the modal keeps the editor aria-hidden.
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  await waitFor(() => expect(checkpoints.remove).toHaveBeenCalledOnce());
  expect(checkpoints.remove.mock.calls[0]).toEqual([['agent_context', 'context'], { checkpointId: 'older' }]);
  expect(await screen.findByText(/Checkpoint deleted/)).toBeVisible();
  expect(screen.queryByText(/r2 · deletion/)).not.toBeInTheDocument();
  // No automatic retry: the save runs again only when the author asks.
  expect(saveDraft).toHaveBeenCalledOnce();
  saveDraft.mockImplementation(async (input) => ({ ...contextDraft, ...input, revision: input.revision + 1 }));
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await waitFor(() => expect(region()).not.toBeInTheDocument());
  expect(saveDraft).toHaveBeenCalledTimes(2);
});

it('shows the same checkpoint list when a skill draft save hits the cap', async () => {
  legacy.save.mockRejectedValue(capError());
  render(<MemoryRouter><SkillEditorSession skill={{ id: 'skill', name: 'help-desk', latestVersion: 1, permissions: {} }} initialDraft={{ revision: 3, baseVersion: 1, note: '', files: [{ path: 'SKILL.md', content: 'Original' }] }} refetchDraft={vi.fn()} /></MemoryRouter>);
  expect(region()).not.toBeInTheDocument();
  // Drive the one-second autosave with fake timers instead of waiting on it.
  vi.useFakeTimers();
  fireEvent.change(screen.getByLabelText('Skill document'), { target: { value: 'Edited' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
  const panel = screen.getByRole('region', { name: 'Recovery checkpoints' });
  expect(checkpoints.list).toHaveBeenCalledWith('skill', 'skill', { pageSize: 100 });
  expect(within(panel).getByRole('button', { name: 'Delete checkpoint r2 deletion' })).toBeEnabled();
  expect(legacy.save).toHaveBeenCalledOnce();
});

it('does not show the checkpoint list for other save failures', async () => {
  const saveDraft = vi.fn().mockRejectedValue(Object.assign(new Error('Unavailable'), { statusCode: 503, code: 'service_unavailable' }));
  mountContext(saveDraft);
  fireEvent.change(screen.getByLabelText('Context file source'), { target: { value: 'Edited policy' } });
  fireEvent.click(screen.getByRole('button', { name: 'Continue to publish' }));
  await screen.findByRole('button', { name: 'Retry' });
  expect(region()).not.toBeInTheDocument();
  expect(checkpoints.list).not.toHaveBeenCalled();
});
