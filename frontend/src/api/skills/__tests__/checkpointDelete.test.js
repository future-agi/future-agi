import { beforeEach, describe, expect, it, vi } from 'vitest';
import axios from 'src/utils/axios';
import { deleteDraftCheckpoint, useDeleteDraftCheckpoint } from '../r3-intake';

vi.mock('src/utils/axios', () => ({ default: { delete: vi.fn(async () => ({ status: 204 })) } }));
// Expose the mutation configuration so the invalidated query parts can be checked directly.
vi.mock('src/api/skills/testing', async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useSkillV11Mutation: (config) => config };
});
// The delete route joins the generated surface when CI regenerates the contracts;
// every other export keeps the real answer.
vi.mock('src/api/contracts/api-surface', async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, apiPath: (template, params = {}) => template.replace(/\{([^}]+)\}/g, (_, key) => encodeURIComponent(params[key])) };
});

beforeEach(() => vi.clearAllMocks());

describe('author checkpoint deletion', () => {
  it('deletes exactly the selected skill checkpoint with the scoped request headers', async () => {
    const config = { headers: { 'X-Synthetic-Scope': 'workspace' } };
    await expect(deleteDraftCheckpoint('skill', 'resource', 'checkpoint', config)).resolves.toEqual({ checkpointId: 'checkpoint', deleted: true });
    expect(axios.delete).toHaveBeenCalledOnce();
    expect(axios.delete).toHaveBeenCalledWith('/model-hub/skills/resource/draft/checkpoints/checkpoint/', config);
  });
  it('uses the context route for agent contexts and refuses a missing selection', async () => {
    await deleteDraftCheckpoint('agent_context', 'context', 'checkpoint');
    expect(axios.delete).toHaveBeenCalledWith('/model-hub/skills/contexts/context/draft/checkpoints/checkpoint/', {});
    await expect(deleteDraftCheckpoint('skill', 'resource', '')).rejects.toThrow('Select the checkpoint');
    await expect(deleteDraftCheckpoint('unknown', 'resource', 'checkpoint')).rejects.toThrow('explicit resource kind');
    expect(axios.delete).toHaveBeenCalledOnce();
  });
  it('refreshes the draft checkpoint list after a confirmed delete', async () => {
    const mutation = useDeleteDraftCheckpoint('agent_context', 'context');
    // useDraftCheckpoints keys its query as [kind, resourceId, 'checkpoints', params]; this prefix invalidates it.
    expect(mutation.invalidate()).toEqual([['agent_context', 'context']]);
    const config = { headers: { 'X-Synthetic-Scope': 'workspace' } };
    await mutation.send({ checkpointId: 'checkpoint' }, config);
    expect(axios.delete).toHaveBeenCalledWith('/model-hub/skills/contexts/context/draft/checkpoints/checkpoint/', config);
  });
});
