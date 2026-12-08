import { createHash, webcrypto } from 'node:crypto';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import axios from 'src/utils/axios';
import { readSkillFile } from 'src/api/skills';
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
// The mapped preview of a proposal check: the proposal arm and its frozen base draft, one skill.
const candidate = { skillId: subjectId, digest: 'proposal-digest', version: null, draftRevision: null };
const base = { skillId: subjectId, digest: 'base-digest', version: null, draftRevision: 4 };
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
    { skillId: subjectId, digest: candidate.digest, files: [revised, same] },
    { skillId: subjectId, digest: base.digest, files: [old, same] },
  ],
};
// The proposal endpoint's wire shape, as the server sends it.
const usage = { known_input_tokens: null, known_output_tokens: null, known_total_tokens: null, unknown_calls: 0, complete: true };
const cost = { known_estimate_usd: '0.01000000', reserved_estimate_usd: '0', unknown_calls: 0, complete: true, pricing_source: 'fixture' };
const proposal = {
  id: proposalId,
  kind: 'revise',
  status: 'completed',
  base_revision: base.draftRevision,
  base_digest: base.digest,
  payload_expired: false,
  proposal: { files: [{ path: revised.path, content: 'Revised' }, { path: same.path, content: 'Unchanged' }], reason: 'Ask first.', changed_paths: [revised.path] },
  missing_information: [],
  exposed_case_ids: [],
  checks: null,
  metrics: { task_usage: usage, judge_usage: usage, task_cost: cost, judge_cost: cost, elapsed_ms: 1, provider_duration_ms: 1 },
  error: null,
  comparison: {
    capabilities: { before_digest: base.digest, after_digest: candidate.digest, changes: [] },
    diff: {
      from: 'draft',
      to: 'draft',
      summary: { added: 0, removed: 0, modified: 1, unchanged: 1 },
      files: [
        { path: old.path, status: 'modified', from_sha256: old.sha256, to_sha256: revised.sha256, from_text: 'Original', to_text: 'Revised' },
        { path: same.path, status: 'unchanged', from_sha256: same.sha256, to_sha256: same.sha256 },
      ],
    },
  },
  verification: null,
};

let client;
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.clearAllMocks();
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
});

function renderReview(result) {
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
}
const PROPOSAL = 'This skill · proposal';
const BASE = 'This skill · base draft r4';
function openFile(result, path, arm) {
  renderReview(result);
  fireEvent.click(screen.getByRole('row', { name: `View ${path} (${arm})` }));
}

it('names the two arms as the check results do, in the table and in each row name', () => {
  renderReview(proposal);
  expect(screen.getAllByText(PROPOSAL)).toHaveLength(2);
  expect(screen.getAllByText(BASE)).toHaveLength(2);
  // The same path is listed once per arm; each row and its menu say which arm it is.
  expect(screen.getByRole('row', { name: `View SKILL.md (${PROPOSAL})` })).toBeInTheDocument();
  expect(screen.getByRole('row', { name: `View SKILL.md (${BASE})` })).toBeInTheDocument();
  expect(screen.getAllByLabelText(/^Actions for SKILL\.md \(/)).toHaveLength(2);
  expect(axios.get).not.toHaveBeenCalled();
});

it.each([
  ['SKILL.md', PROPOSAL, 'Revised'],
  ['SKILL.md', BASE, 'Original'],
  ['policy.md', PROPOSAL, 'Unchanged'],
  ['policy.md', BASE, 'Unchanged'],
])('opens %s in %s from the proposal, before consent', async (path, arm, expected) => {
  openFile(proposal, path, arm);
  expect(await screen.findByText(expected)).toBeVisible();
  expect(screen.getByText('Matches the reviewed file.')).toBeVisible();
  expect(axios.get).toHaveBeenCalledTimes(1);
  expect(axios.get).toHaveBeenCalledWith(
    expect.stringContaining(`/skills/${subjectId}/assist/${proposalId}/`),
    expect.objectContaining({ headers: { 'X-Organization-Id': 'org', 'X-Workspace-Id': 'workspace' } }),
  );
  expect(readSkillFile).not.toHaveBeenCalled();
});

it.each([
  ['a different base draft', { ...proposal, base_digest: 'different-base' }],
  ['a diff without the file', { ...proposal, comparison: { ...proposal.comparison, diff: { ...proposal.comparison.diff, files: [] } } }],
  ['text that does not match the reviewed file', { ...proposal, proposal: { ...proposal.proposal, files: [{ path: same.path, content: 'Changed' }] } }],
  ['an expired proposal', { ...proposal, payload_expired: true, proposal: null, comparison: null }],
  ['another proposal', { ...proposal, id: '33333333-3333-4333-8333-333333333333' }],
])('refuses %s without reading the draft or showing the text', async (_, result) => {
  openFile(result, 'policy.md', BASE);
  expect(await screen.findByText("This file's content isn't available for inspection.")).toBeVisible();
  expect(screen.queryByText('Changed')).not.toBeInTheDocument();
  expect(screen.queryByText('Unchanged')).not.toBeInTheDocument();
  expect(axios.get).toHaveBeenCalledTimes(1);
  expect(readSkillFile).not.toHaveBeenCalled();
});
