import { createHash, webcrypto } from 'node:crypto';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import axios from 'src/utils/axios';
import TestInventoryReview from './TestInventoryReview';

vi.mock('src/auth/hooks', () => ({
  useAuthContext: () => ({ authenticated: true, user: { id: 'author' } }),
}));
vi.mock('src/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: 'org' }),
}));
vi.mock('src/contexts/WorkspaceContext', () => ({
  useWorkspace: () => ({ isReady: true, currentWorkspaceId: 'workspace' }),
}));
vi.mock('src/utils/axios', () => ({ default: { get: vi.fn() } }));
vi.mock('src/api/skills', () => ({ readSkillFile: vi.fn() }));
vi.mock('src/api/skills/context-production', () => ({ readContextText: vi.fn() }));
vi.mock('src/components/iconify', () => ({ default: () => null }));

const subjectId = '11111111-1111-4111-8111-111111111111';
const proposalId = '22222222-2222-4222-8222-222222222222';
const file = (path, text) => ({
  path,
  sha256: createHash('sha256').update(text).digest('hex'),
  sizeBytes: text.length,
  flags: [],
});
const candidate = { skillId: subjectId, digest: 'proposal-digest' };
const base = { skillId: subjectId, digest: 'base-digest', draftRevision: 4 };
const old = file('SKILL.md', 'Original');
const revised = file('SKILL.md', 'Revised');
const same = file('policy.md', 'Unchanged');
const preview = {
  candidate,
  base,
  assistProposalId: proposalId,
  fingerprint: 'plan',
  outboundFindings: [],
  inventory: [
    { ...candidate, files: [revised, same] },
    { ...base, files: [old, same] },
  ],
};
const proposal = {
  id: proposalId,
  kind: 'revise',
  status: 'completed',
  payload_expired: false,
  base_digest: base.digest,
  proposal: { files: [{ path: revised.path, content: 'Revised' }, { path: same.path, content: 'Unchanged' }] },
  comparison: {
    capabilities: { before_digest: base.digest, after_digest: candidate.digest },
    diff: { files: [
      { path: old.path, status: 'modified', from_sha256: old.sha256, from_text: 'Original' },
      { path: same.path, status: 'unchanged', from_sha256: same.sha256 },
    ] },
  },
};

let client;
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  axios.get.mockReset();
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
});

function openFile(result, path, arm) {
  axios.get.mockResolvedValue({ data: { result } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TestInventoryReview
          subjectId={subjectId}
          subjectKind="skill"
          preview={preview}
          value={{ fingerprint: 'plan', classifications: [], falsePositiveSecretFindings: [] }}
          onChange={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getAllByRole('row', { name: `View ${path}` })[arm]);
}

it.each([
  ['SKILL.md', 0, 'Revised'],
  ['SKILL.md', 1, 'Original'],
  ['policy.md', 1, 'Unchanged'],
])('opens %s in inventory arm %i before consent', async (path, arm, expected) => {
  openFile(proposal, path, arm);
  expect(await screen.findByText(expected)).toBeVisible();
  expect(axios.get).toHaveBeenCalledTimes(1);
  expect(axios.get).toHaveBeenCalledWith(
    expect.stringContaining(`/skills/${subjectId}/assist/${proposalId}/`),
    expect.objectContaining({ headers: { 'X-Organization-Id': 'org', 'X-Workspace-Id': 'workspace' } }),
  );
});

it.each([
  { ...proposal, base_digest: 'different-base' },
  { ...proposal, comparison: { ...proposal.comparison, diff: { files: [] } } },
  { ...proposal, proposal: { files: [{ path: same.path, content: 'Changed' }] } },
])('refuses mismatched or missing proposal evidence without reading the draft', async (result) => {
  openFile(result, 'policy.md', 1);
  expect(await screen.findByText("This file's content isn't available for inspection.")).toBeVisible();
  expect(screen.queryByText('Changed')).not.toBeInTheDocument();
  expect(axios.get).toHaveBeenCalledTimes(1);
});
