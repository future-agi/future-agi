import { webcrypto } from 'node:crypto';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import AssistPanel from './AssistPanel';

const state = vi.hoisted(() => ({
  options: null,
  results: null,
  proposal: null,
  proposalProps: null,
  preview: vi.fn(),
  create: vi.fn(),
  apply: vi.fn(),
  refetch: vi.fn(),
  resultsArgs: vi.fn(),
}));
const DIGEST = `sha256:${'b'.repeat(64)}`;

vi.mock('src/api/skills/assist', () => ({
  usePreviewSkillAssist: () => ({ mutateAsync: state.preview, isPending: false }),
  useCreateSkillAssist: () => ({ mutateAsync: state.create, isPending: false }),
  useApplySkillAssist: () => ({ mutateAsync: state.apply, isPending: false }),
  useCancelSkillAssist: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSkillAssist: (_skillId, proposalId) => ({ data: proposalId ? state.proposal : undefined, refetch: state.refetch }),
}));
vi.mock('src/api/skills/testing', () => ({
  isActiveSkillJob: (status) => ['queued', 'running', 'cancelling'].includes(status),
  useSkillTestingOptions: () => ({ data: state.options, refetch: vi.fn() }),
  useSkillTestResults: (...args) => {
    state.resultsArgs(...args);
    return { data: state.results, refetch: vi.fn() };
  },
  useSkillTestAttempt: (_skillId, _runId, attemptId) => ({ data: { case: { prompt: `Prompt for ${attemptId}`, fixtures: [], reviewed: true } }, refetch: vi.fn() }),
  useSkillV11Scope: () => ({ identity: 'org:workspace:author' }),
}));
vi.mock('src/api/skills/digest', () => ({ skillFilesDigest: async () => DIGEST }));
vi.mock('./AssistProposal', () => ({
  default: (props) => {
    state.proposalProps = props;
    return <div>Proposal under review</div>;
  },
}));

const skill = { id: 'skill', name: 'refund-policy', permissions: { canRunTests: true } };
const draft = { revision: 3, files: [{ path: 'SKILL.md', content: 'Saved instructions' }], baseVersion: 1 };
// The production side fails everywhere on purpose: only the tested draft's verdicts decide a failure.
const resultRow = (caseId, title, candidateVerdicts = {}) => ({
  caseId,
  title,
  expectedTrigger: true,
  change: 'unchanged',
  answerComparisons: [],
  variants: [
    { variant: 'production', attempts: [{ id: `${caseId}-production`, routingVerdict: 'fail', deliveryVerdict: 'fail', answerVerdict: 'fail' }] },
    { variant: 'candidate', planned: 1, completed: 1, attempts: [{ id: `${caseId}-candidate`, repeatIndex: 0, status: 'completed', routingVerdict: 'pass', deliveryVerdict: 'not_graded', answerVerdict: 'pass', ...candidateVerdicts }] },
  ],
});
const refundRow = resultRow('case-refund', 'Refund amount', { answerVerdict: 'fail' });
const routingRow = resultRow('case-routing', 'Wrong skill chosen', { routingVerdict: 'fail' });
const passingRow = resultRow('case-status', 'Order status');
const plan = { inputFingerprint: 'plan', providerDisclosure: { provider: 'fixture-provider' }, estimate: { upperBoundUsd: '0.10' }, allowance: { inputBytes: 100, maxOutputTokens: 4096, deadlineSeconds: 60 }, outboundFindings: [] };

const mount = (props = {}) => render(
  <MemoryRouter>
    <AssistPanel skill={skill} draft={draft} kind="revise" sourceRunId="run-1" caseIds={['case-refund']} {...props} />
  </MemoryRouter>,
);
async function chooseModelAndStop() {
  fireEvent.mouseDown(screen.getByLabelText('Workspace model'));
  fireEvent.click(await screen.findByRole('option', { name: 'fixture-model' }));
  fireEvent.change(screen.getByLabelText('Estimated-cost stop (USD)'), { target: { value: '1.00' } });
}
const previewButton = () => screen.getByRole('button', { name: 'Preview data and spend' });

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal('crypto', webcrypto);
  state.options = { enabled: true, assistEnabled: true, models: [{ modelId: 'fixture-model', canRun: true }] };
  state.results = { results: [refundRow, passingRow, routingRow], totalPages: 1 };
  state.proposal = null;
  state.proposalProps = null;
  state.preview.mockResolvedValue(plan);
  state.create.mockResolvedValue({ id: 'proposal-1', status: 'queued' });
  state.apply.mockResolvedValue({ ...draft, revision: 4, files: [...draft.files, { path: 'references/refunds.md', content: 'Ask for the order first.' }] });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('revise from failures in the assist panel', () => {
  it('lists the test cases the tested draft failed and keeps the preselected one', () => {
    mount();
    expect(screen.getByText('Revise from failures')).toBeInTheDocument();
    expect(state.resultsArgs).toHaveBeenCalledWith('skill', 'run-1', { pageSize: 20 });
    expect(screen.getByRole('checkbox', { name: 'Refund amount · failed' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Wrong skill chosen · failed' })).not.toBeChecked();
    expect(screen.queryByText(/Order status/)).not.toBeInTheDocument();
    expect(screen.getByText('Prompt for case-refund-candidate')).toBeInTheDocument();
    expect(screen.queryByText('Prompt for case-routing-candidate')).not.toBeInTheDocument();
    expect(screen.getByText(/marked as used in assistance/)).toBeInTheDocument();
  });

  it('sends only the chosen failing cases, dropping a preselected case that passed', async () => {
    mount({ caseIds: ['case-status', 'case-refund'] });
    await chooseModelAndStop();
    fireEvent.click(previewButton());
    await waitFor(() => expect(state.preview).toHaveBeenCalledTimes(1));
    expect(state.preview).toHaveBeenCalledWith({
      kind: 'revise',
      revision: 3,
      expectedDigest: DIGEST,
      sourceRunId: 'run-1',
      caseIds: ['case-refund'],
      model: { modelId: 'fixture-model', temperature: 0, maxOutputTokens: 4096 },
      maxEstimatedCostUsd: '1.00',
    });
    expect(state.create).not.toHaveBeenCalled();
  });

  it('keeps the preview disabled until a failing case is chosen', async () => {
    mount({ caseIds: [] });
    await chooseModelAndStop();
    expect(previewButton()).toBeDisabled();
    expect(screen.getByText('Choose failing test cases')).toBeInTheDocument();
    expect(screen.queryByText(/marked as used in assistance/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Wrong skill chosen · failed' }));
    expect(previewButton()).toBeEnabled();
    expect(screen.queryByText('Choose failing test cases')).not.toBeInTheDocument();
  });

  it('stops offering more cases once ten are chosen', () => {
    const rows = Array.from({ length: 11 }, (_, index) => resultRow(`case-${index + 1}`, `Case ${index + 1}`, { answerVerdict: 'fail' }));
    state.results = { results: rows, totalPages: 1 };
    mount({ caseIds: rows.slice(0, 10).map((row) => row.caseId) });
    expect(screen.getByRole('checkbox', { name: 'Case 11 · failed' })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: 'Case 1 · failed' })).toBeEnabled();
    expect(screen.getByText(/^Choose 1 to 10\./)).toBeInTheDocument();
  });

  it('says there is nothing to revise when the tested draft passed every case', () => {
    state.results = { results: [passingRow], totalPages: 1 };
    mount();
    expect(screen.getByText(/passed every test case in this run/)).toBeInTheDocument();
    expect(screen.queryAllByRole('checkbox', { name: /· failed$/ })).toHaveLength(0);
  });

  it('shows nothing while assistance is turned off for the workspace', () => {
    state.options = { ...state.options, assistEnabled: false };
    const { container } = mount();
    expect(container).toBeEmptyDOMElement();
    expect(state.preview).not.toHaveBeenCalled();
  });

  it('hands the proposal to review and saves it as the draft from its base identity', async () => {
    const onApplied = vi.fn();
    state.proposal = { id: 'proposal-1', status: 'completed', kind: 'revise', baseRevision: 3, baseDigest: 'sha256:base', proposal: { files: [] }, missingInformation: [], exposedCaseIds: ['case-refund'], payloadExpired: false, error: null };
    mount({ onApplied });
    await chooseModelAndStop();
    fireEvent.click(previewButton());
    await screen.findByText('Confirm outbound processing');
    fireEvent.click(screen.getByRole('checkbox', { name: /I reviewed the outbound data/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Generate proposal' }));
    await screen.findByText('Proposal under review');
    expect(state.create).toHaveBeenCalledWith(expect.objectContaining({ kind: 'revise', sourceRunId: 'run-1', caseIds: ['case-refund'], expectedInputFingerprint: 'plan', acknowledgeProviderProcessing: true }));
    expect(state.proposalProps.skill).toBe(skill);
    expect(state.proposalProps.onRefresh).toBe(state.refetch);
    expect(state.apply).not.toHaveBeenCalled();
    await act(async () => {
      await state.proposalProps.onApply();
    });
    expect(state.apply).toHaveBeenCalledWith({ revision: 3, expectedDigest: 'sha256:base' });
    expect(await screen.findByText(/Saved as your draft\. Nothing was published\./)).toBeInTheDocument();
    expect(onApplied).toHaveBeenCalledWith(expect.objectContaining({ revision: 4 }));
  });
});
