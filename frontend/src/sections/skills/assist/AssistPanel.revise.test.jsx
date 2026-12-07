import { webcrypto } from 'node:crypto';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import AssistPanel from './AssistPanel';

const api = vi.hoisted(() => ({ options: null, results: null, proposal: null, proposalProps: null, preview: vi.fn(), create: vi.fn(), apply: vi.fn(), resultsHook: vi.fn() }));
const DIGEST = `sha256:${'a'.repeat(64)}`;

vi.mock('src/api/skills/assist', () => ({
  usePreviewSkillAssist: () => ({ mutateAsync: api.preview, isPending: false }),
  useCreateSkillAssist: () => ({ mutateAsync: api.create, isPending: false }),
  useApplySkillAssist: () => ({ mutateAsync: api.apply, isPending: false }),
  useCancelSkillAssist: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSkillAssist: (_skillId, proposalId) => (proposalId ? { data: api.proposal, refetch: vi.fn() } : { data: undefined, refetch: vi.fn() }),
}));
vi.mock('src/api/skills/testing', () => ({
  isActiveSkillJob: (status) => ['queued', 'running', 'cancelling'].includes(status),
  useSkillTestingOptions: () => ({ data: api.options, refetch: vi.fn() }),
  useSkillTestResults: (...args) => { api.resultsHook(...args); return { data: api.results, refetch: vi.fn() }; },
  useSkillTestAttempt: () => ({ data: { case: { prompt: 'Return the approved refund amount.', fixtures: [], reviewed: true } }, refetch: vi.fn() }),
  useSkillV11Scope: () => ({ identity: 'org:workspace:user' }),
}));
vi.mock('src/api/skills/digest', () => ({ skillFilesDigest: async () => DIGEST }));
vi.mock('./AssistProposal', () => ({ default: (props) => { api.proposalProps = props; return <div>Proposal review</div>; } }));

const skill = { id: 'skill', name: 'refund-policy', permissions: { canRunTests: true } };
const draft = { revision: 3, files: [{ path: 'SKILL.md', content: 'Saved instructions' }], baseVersion: 1 };
const row = (caseId, title, answerVerdict) => ({
  caseId, title, expectedTrigger: true, change: 'unchanged', answerComparisons: [],
  variants: [{ variant: 'candidate', planned: 1, completed: 1, loaded: 1, answerPassed: answerVerdict === 'pass' ? 1 : 0, answerGraded: 1, deliveryPassed: 0, inconsistent: false, attempts: [{ id: `${caseId}-attempt`, repeatIndex: 0, status: 'completed', routingVerdict: 'pass', deliveryVerdict: 'not_graded', answerVerdict }] }],
});
const plan = { inputFingerprint: 'plan', providerDisclosure: { provider: 'fixture-provider' }, estimate: { upperBoundUsd: '0.10' }, allowance: { inputBytes: 100, maxOutputTokens: 4096, deadlineSeconds: 60 }, outboundFindings: [] };

const mount = (props = {}) => render(<MemoryRouter><AssistPanel skill={skill} draft={draft} kind="revise" sourceRunId="run-1" caseIds={['case-fail']} {...props} /></MemoryRouter>);
async function configure() {
  fireEvent.mouseDown(screen.getByLabelText('Workspace model'));
  fireEvent.click(await screen.findByRole('option', { name: 'fixture-model' }));
  fireEvent.change(screen.getByLabelText('Estimated-cost stop (USD)'), { target: { value: '1.00' } });
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal('crypto', webcrypto);
  api.options = { enabled: true, assistEnabled: true, models: [{ modelId: 'fixture-model', canRun: true }] };
  api.results = { results: [row('case-fail', 'Refund amount', 'fail'), row('case-pass', 'Order status', 'pass')], totalPages: 1 };
  api.proposal = null;
  api.proposalProps = null;
  api.preview.mockResolvedValue(plan);
  api.create.mockResolvedValue({ id: 'proposal-1', status: 'queued' });
  api.apply.mockResolvedValue({ ...draft, revision: 4, files: [...draft.files, { path: 'references/refunds.md', content: 'Ask first.' }] });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('revise from failures', () => {
  it('lists only failing test cases from the source run and keeps the preselection', () => {
    mount();
    expect(screen.getByText('Revise from failures')).toBeInTheDocument();
    expect(api.resultsHook).toHaveBeenCalledWith('skill', 'run-1', { pageSize: 20 });
    expect(screen.getByRole('checkbox', { name: 'Refund amount · failed' })).toBeChecked();
    expect(screen.queryByText(/Order status/)).not.toBeInTheDocument();
    expect(screen.getByText('Return the approved refund amount.')).toBeInTheDocument();
    expect(screen.getByText(/marked as used in assistance/)).toBeInTheDocument();
  });

  it('previews only selected failing cases and never a preselected passing case', async () => {
    mount({ caseIds: ['case-fail', 'case-pass'] });
    await configure();
    fireEvent.click(screen.getByRole('button', { name: 'Preview data and spend' }));
    await waitFor(() => expect(api.preview).toHaveBeenCalledTimes(1));
    expect(api.preview).toHaveBeenCalledWith({
      kind: 'revise', revision: 3, expectedDigest: DIGEST, sourceRunId: 'run-1', caseIds: ['case-fail'],
      model: { modelId: 'fixture-model', temperature: 0, maxOutputTokens: 4096 }, maxEstimatedCostUsd: '1.00',
    });
    expect(api.create).not.toHaveBeenCalled();
  });

  it('cannot preview until a failing test case is selected', async () => {
    mount({ caseIds: [] });
    await configure();
    expect(screen.getByRole('button', { name: 'Preview data and spend' })).toBeDisabled();
    expect(screen.getByText('Choose failing test cases')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Refund amount · failed' }));
    expect(screen.getByRole('button', { name: 'Preview data and spend' })).toBeEnabled();
  });

  it('explains when the tested draft passed every case', () => {
    api.results = { results: [row('case-pass', 'Order status', 'pass')], totalPages: 1 };
    mount();
    expect(screen.getByText(/passed every test case in this run/)).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /failed/ })).not.toBeInTheDocument();
  });

  it('renders nothing when assistance is off for the workspace', () => {
    api.options = { ...api.options, assistEnabled: false };
    const { container } = mount();
    expect(container).toBeEmptyDOMElement();
    expect(api.preview).not.toHaveBeenCalled();
  });

  it('saves the reviewed proposal as a draft with the proposal base identity', async () => {
    const onApplied = vi.fn();
    api.proposal = { id: 'proposal-1', status: 'completed', kind: 'revise', baseRevision: 3, baseDigest: 'sha256:base', proposal: { files: [] }, missingInformation: [], exposedCaseIds: ['case-fail'], payloadExpired: false, error: null };
    mount({ onApplied });
    await configure();
    fireEvent.click(screen.getByRole('button', { name: 'Preview data and spend' }));
    await screen.findByText('Confirm outbound processing');
    fireEvent.click(screen.getByRole('checkbox', { name: /I reviewed the outbound data/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Generate proposal' }));
    await screen.findByText('Proposal review');
    expect(api.create).toHaveBeenCalledWith(expect.objectContaining({ kind: 'revise', caseIds: ['case-fail'], expectedInputFingerprint: 'plan', acknowledgeProviderProcessing: true }));
    expect(api.proposalProps.skill).toBe(skill);
    expect(typeof api.proposalProps.onRefresh).toBe('function');
    expect(api.apply).not.toHaveBeenCalled();
    await act(async () => { await api.proposalProps.onApply(); });
    expect(api.apply).toHaveBeenCalledWith({ revision: 3, expectedDigest: 'sha256:base' });
    expect(await screen.findByText(/Saved as your draft\. Nothing was published\./)).toBeInTheDocument();
    expect(onApplied).toHaveBeenCalledWith(expect.objectContaining({ revision: 4 }));
  });
});
