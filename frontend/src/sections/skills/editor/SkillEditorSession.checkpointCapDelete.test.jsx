vi.mock('./useDraftChecks', () => ({ default: () => ({ current: true, pending: false, checks: { summary: { errors: 0, warnings: 0 }, items: [] } }) }));
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import axios from 'src/utils/axios';
import SkillEditorSession from './SkillEditorSession';

// The panel lists and deletes checkpoints through the real API module and contract
// routes; only the network, the signed-in scope and unrelated editor parts are mocked.
vi.mock('src/utils/axios', () => ({ default: { get: vi.fn(), delete: vi.fn() } }));
vi.mock('src/auth/hooks', () => ({ useAuthContext: () => ({ authenticated: true, loading: false, user: { id: 'author' } }) }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => ({ isReady: true, currentOrganizationId: 'org' }) }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => ({ isReady: true, currentWorkspaceId: 'workspace' }) }));
vi.mock('src/api/skills/testing', async (importOriginal) => ({ ...(await importOriginal()), useSkillTestingOptions: () => ({ data: { assistEnabled: false } }) }));
vi.mock('src/api/skills/context-skill-inventory', () => ({ useLinkedSkillUpstream: () => ({}) }));
const legacy = vi.hoisted(() => ({ save: vi.fn(), discard: vi.fn() }));
vi.mock('src/api/skills', () => ({ useSaveSkillDraft: () => ({ mutateAsync: legacy.save }), useDiscardSkillDraft: () => ({ mutateAsync: legacy.discard }), getSkillErrorCode: (error) => error.code, useSkillsLimits: () => ({ data: undefined }) }));
vi.mock('./SkillFileEditor', () => ({ default: ({ file, readOnly, onChange }) => <textarea aria-label="Context file source" value={file.content} readOnly={readOnly} onChange={(event) => onChange(event.target.value)} /> }));
vi.mock('./PublishDialog', () => ({ default: () => null }));
vi.mock('../tests/EditorTestsPanel', () => ({ default: () => null }));
vi.mock('../assist/AssistPanel', () => ({ default: () => null }));
vi.mock('./DraftChecksPanel', () => ({ default: () => null }));
vi.mock('src/sections/skills/components/FileTree', () => ({ default: ({ files, onSelect, onDelete, onRename }) => <nav>{files.map((file) => <button key={file.path} onClick={() => onSelect(file.path)}>{file.path}</button>)}<button onClick={() => onDelete('references/policy.md')}>Confirm supporting-file deletion</button><button onClick={() => onRename('references/policy.md', 'references/renamed.md')}>Rename supporting file</button></nav> }));

const digest = `sha256:${'a'.repeat(64)}`;
const recovery = `sha256:${'b'.repeat(64)}`;
const future = '2099-01-01T00:00:00Z';
const contextDraft = { revision: 4, baseVersion: 2, expectedHeadVersion: 2, files: [{ path: 'AGENTS.md', content: 'Standing policy' }, { path: 'references/policy.md', content: 'Keep this until checkpointed' }], note: '', description: 'Purpose', contextSpec: { description: 'Purpose', links: [] }, resolvedLock: { schema: 1, links: [] }, digest, recoveryDigest: recovery };
const capError = () => Object.assign(new Error('The 20 retained checkpoints are full. Save or delete a checkpoint to continue.'), { statusCode: 429, code: 'context_rate_limited' });
const listUrl = '/model-hub/skills/contexts/context/draft/checkpoints/';
const scopeHeaders = { 'X-Organization-Id': 'org', 'X-Workspace-Id': 'workspace' };
const region = () => screen.queryByRole('region', { name: 'Recovery checkpoints' });
const server = { rows: [] };
const saveInput = (draft, revision) => ({ revision, baseVersion: draft.baseVersion, files: draft.files, note: draft.note, description: draft.description });
const acknowledge = async (input) => ({ ...contextDraft, ...input, revision: input.revision + 1 });
async function deleteFirstCheckpoint(panel) {
  await within(panel).findByText(/r2 · deletion/);
  fireEvent.click(within(panel).getByRole('button', { name: 'Delete checkpoint r2 deletion' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete checkpoint' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  expect(await screen.findByText(/Checkpoint deleted/)).toBeVisible();
  await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeEnabled());
}

function mount(resourceApi, onReview) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(<QueryClientProvider client={client}><MemoryRouter><SkillEditorSession kind="agent_context" scopeKey="org:workspace:author:context" skill={{ id: 'context', name: 'refund-context', latestVersion: 2 }} initialDraft={contextDraft} resourceApi={resourceApi} refetchDraft={vi.fn()} onReview={onReview} /></MemoryRouter></QueryClientProvider>);
}

beforeEach(() => {
  vi.clearAllMocks();
  server.rows = [
    { id: 'older', resource_id: 'context', draft_revision: 2, reason: 'deletion', digest, created_at: '2026-11-01T00:00:00Z', expires_at: future, payload_expired: false, restored_revision: null },
    { id: 'cleared', resource_id: 'context', draft_revision: 1, reason: 'manual', digest, created_at: '2026-10-01T00:00:00Z', expires_at: future, payload_expired: true, restored_revision: null },
  ];
  axios.get.mockImplementation(async (url) => {
    if (url !== listUrl) throw new Error(`Unexpected GET ${url}`);
    return { data: { result: { results: server.rows, count: server.rows.length, page: 1, page_size: 100, total_pages: 1 } } };
  });
  axios.delete.mockImplementation(async (url) => {
    server.rows = server.rows.map((row) => (url === `${listUrl}${row.id}/` ? { ...row, payload_expired: true } : row));
    return { status: 204 };
  });
});
afterEach(cleanup);

it('resumes a context file deletion refused at the checkpoint cap once the author deletes a checkpoint', async () => {
  const checkpointDraft = vi.fn().mockRejectedValueOnce(capError()).mockResolvedValueOnce({ checkpoint: { id: 'deletion' } });
  const saveDraft = vi.fn(async (input) => ({ ...contextDraft, ...input, revision: input.revision + 1 }));
  const onReview = vi.fn();
  mount({
    saveDraft, checkpointDraft, discardDraft: vi.fn(),
    saveInput: (draft, revision) => ({ revision, baseVersion: draft.baseVersion, files: draft.files, note: draft.note, description: draft.description }),
  }, onReview);
  fireEvent.click(screen.getByRole('button', { name: 'Confirm supporting-file deletion' }));
  const panel = await screen.findByRole('region', { name: 'Recovery checkpoints' });
  // The draft was already saved; the cap refused the deletion's recovery checkpoint.
  expect(within(panel).getByText(/the recovery checkpoint for this change could not be taken and the change was not applied/)).toBeVisible();
  expect(within(panel).queryByText(/this draft was not saved/)).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'references/policy.md' })).toBeInTheDocument();
  expect(saveDraft).not.toHaveBeenCalled();

  // The panel reads this draft's checkpoints from the context route.
  await within(panel).findByText(/r2 · deletion/);
  expect(axios.get).toHaveBeenCalledOnce();
  expect(axios.get.mock.calls[0][1]).toMatchObject({ params: { page_size: 100 }, headers: scopeHeaders });
  fireEvent.click(within(panel).getByRole('button', { name: 'Delete checkpoint r2 deletion' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete checkpoint' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  await waitFor(() => expect(axios.delete).toHaveBeenCalledOnce());
  expect(axios.delete).toHaveBeenCalledWith(`${listUrl}older/`, { headers: scopeHeaders });
  // The confirmed delete refreshes the list from the server.
  await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
  expect(await screen.findByText(/Checkpoint deleted/)).toBeVisible();
  expect(checkpointDraft).toHaveBeenCalledOnce();

  // Retry resumes the retained deletion: the same checkpoint request, then the file goes.
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await waitFor(() => expect(screen.queryByRole('button', { name: 'references/policy.md' })).not.toBeInTheDocument());
  expect(checkpointDraft).toHaveBeenCalledTimes(2);
  expect(checkpointDraft.mock.calls[0][0]).toEqual({ revision: 4, expectedDigest: recovery, reason: 'deletion', suspend: false });
  expect(checkpointDraft.mock.calls[1]).toEqual(checkpointDraft.mock.calls[0]);
  expect(region()).not.toBeInTheDocument();
  expect(screen.queryByText(/Deletion was not applied/)).not.toBeInTheDocument();

  // The author continues: the deletion is saved like any other edit.
  await waitFor(() => expect(screen.getByRole('button', { name: 'Continue to publish' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Continue to publish' }));
  await waitFor(() => expect(onReview).toHaveBeenCalledOnce());
  expect(saveDraft).toHaveBeenCalledOnce();
  expect(saveDraft.mock.calls[0][0].files.map((file) => file.path)).toEqual(['AGENTS.md']);
  expect(legacy.save).not.toHaveBeenCalled();
});

it('keeps Retry for other refused operations disabled', async () => {
  const checkpointDraft = vi.fn().mockRejectedValueOnce(Object.assign(new Error('Unavailable'), { statusCode: 503, code: 'service_unavailable' }));
  mount({
    saveDraft: vi.fn(), checkpointDraft, discardDraft: vi.fn(),
    saveInput: (draft, revision) => ({ revision, baseVersion: draft.baseVersion, files: draft.files, note: draft.note, description: draft.description }),
  }, vi.fn());
  fireEvent.click(screen.getByRole('button', { name: 'Confirm supporting-file deletion' }));
  await screen.findByText(/Deletion was not applied/);
  expect(screen.getByRole('button', { name: 'Retry' })).toBeDisabled();
  expect(region()).not.toBeInTheDocument();
  expect(axios.get).not.toHaveBeenCalled();
});

it('does not rename a file whose deletion is waiting at the checkpoint cap', async () => {
  const checkpointDraft = vi.fn().mockRejectedValueOnce(capError()).mockResolvedValueOnce({ checkpoint: { id: 'deletion' } });
  mount({ saveDraft: vi.fn(acknowledge), checkpointDraft, discardDraft: vi.fn(), saveInput }, vi.fn());
  fireEvent.click(screen.getByRole('button', { name: 'Confirm supporting-file deletion' }));
  await screen.findByRole('region', { name: 'Recovery checkpoints' });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeEnabled());

  fireEvent.click(screen.getByRole('button', { name: 'Rename supporting file' }));
  expect(await screen.findByText(/This file cannot be renamed until its deletion finishes/)).toBeVisible();
  expect(screen.getByRole('button', { name: 'references/policy.md' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'references/renamed.md' })).not.toBeInTheDocument();

  // Retry still deletes the same file with the same checkpoint request.
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await waitFor(() => expect(screen.queryByRole('button', { name: 'references/policy.md' })).not.toBeInTheDocument());
  expect(checkpointDraft).toHaveBeenCalledTimes(2);
  expect(checkpointDraft.mock.calls[1]).toEqual(checkpointDraft.mock.calls[0]);
  expect(screen.queryByRole('button', { name: 'references/renamed.md' })).not.toBeInTheDocument();
});

it('says the draft was not saved when the save before a file deletion hits the cap, then saves and checkpoints on Retry', async () => {
  const saveDraft = vi.fn().mockRejectedValueOnce(capError()).mockImplementation(acknowledge);
  const checkpointDraft = vi.fn().mockResolvedValue({ checkpoint: { id: 'deletion' } });
  mount({ saveDraft, checkpointDraft, discardDraft: vi.fn(), saveInput }, vi.fn());
  // Unsaved edits make the deletion save first; that save is what the cap refuses.
  fireEvent.change(screen.getByLabelText('Context file source'), { target: { value: 'Edited policy' } });
  fireEvent.click(screen.getByRole('button', { name: 'Confirm supporting-file deletion' }));
  const panel = await screen.findByRole('region', { name: 'Recovery checkpoints' });
  expect(within(panel).getByText(/this draft was not saved/)).toBeVisible();
  expect(within(panel).queryByText(/the recovery checkpoint for this change could not be taken/)).not.toBeInTheDocument();
  expect(saveDraft).toHaveBeenCalledOnce();
  expect(checkpointDraft).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'references/policy.md' })).toBeInTheDocument();

  await deleteFirstCheckpoint(panel);
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await waitFor(() => expect(screen.queryByRole('button', { name: 'references/policy.md' })).not.toBeInTheDocument());
  // The save runs again, then the recovery checkpoint is taken of the saved revision.
  expect(saveDraft).toHaveBeenCalledTimes(2);
  expect(saveDraft.mock.calls[1][0].files.find((item) => item.path === 'AGENTS.md').content).toBe('Edited policy');
  expect(checkpointDraft).toHaveBeenCalledOnce();
  expect(saveDraft.mock.invocationCallOrder[1]).toBeLessThan(checkpointDraft.mock.invocationCallOrder[0]);
  expect(checkpointDraft.mock.calls[0][0]).toEqual({ revision: 5, expectedDigest: recovery, reason: 'deletion', suspend: false });
  expect(region()).not.toBeInTheDocument();
  expect(screen.queryByText(/Deletion was not applied/)).not.toBeInTheDocument();
});

it('does not apply a resumed deletion when the author typed after the cap refusal', async () => {
  const checkpointDraft = vi.fn().mockRejectedValueOnce(capError()).mockResolvedValueOnce({ checkpoint: { id: 'deletion' } });
  mount({ saveDraft: vi.fn(acknowledge), checkpointDraft, discardDraft: vi.fn(), saveInput }, vi.fn());
  fireEvent.click(screen.getByRole('button', { name: 'Confirm supporting-file deletion' }));
  const panel = await screen.findByRole('region', { name: 'Recovery checkpoints' });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeEnabled());
  fireEvent.change(screen.getByLabelText('Context file source'), { target: { value: 'Typed after the refusal' } });
  expect(screen.getByLabelText('Context file source')).toHaveValue('Typed after the refusal');

  await deleteFirstCheckpoint(panel);
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  // The earlier refusal message is cleared when Retry starts.
  expect(screen.queryByText(/Deletion was not applied/)).not.toBeInTheDocument();
  await waitFor(() => expect(checkpointDraft).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(region()).not.toBeInTheDocument());
  expect(await screen.findByText(/Deletion was not applied/)).toBeVisible();
  // Refused by the edit check, not by a failed request: that would keep Retry on screen.
  expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  expect(checkpointDraft.mock.calls[0][1]).toEqual({ idempotencyKey: expect.any(String) });
  expect(checkpointDraft.mock.calls[1]).toEqual(checkpointDraft.mock.calls[0]);
  expect(screen.getByRole('button', { name: 'references/policy.md' })).toBeInTheDocument();
  expect(screen.getByLabelText('Context file source')).toHaveValue('Typed after the refusal');
});
