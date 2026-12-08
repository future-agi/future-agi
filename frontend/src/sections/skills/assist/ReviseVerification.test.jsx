import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import AssistProposal from './AssistProposal';

const api = vi.hoisted(() => ({ suite: null, run: null, setup: null, runHook: vi.fn() }));

vi.mock('src/api/skills/testing', () => ({
  isActiveSkillJob: (status) => ['queued', 'running', 'cancelling'].includes(status),
  useSkillTestSuite: () => ({ data: api.suite, refetch: vi.fn() }),
  useSkillTestRun: (...args) => { api.runHook(...args); return { data: api.run }; },
}));
vi.mock('src/sections/skills/components/TextDiff', () => ({ default: ({ fromText, toText }) => <div data-testid="diff">{fromText} → {toText}</div> }));
vi.mock('../tests/TestRunSetup', () => ({
  default: (props) => {
    api.setup = props;
    return <button type="button" onClick={() => props.onStarted({ id: 'run-1', status: 'queued' })}>Start check</button>;
  },
}));
vi.mock('../tests/TestRunResults', () => ({ default: ({ runId }) => <div>Check results for {runId}</div> }));

const skill = { id: 'skill', name: 'refund-policy', labels: [], permissions: { canRunTests: true } };
const arm = (answerPassed) => ({ planned: 1, completed: 1, routingPassed: 1, routingGraded: 1, deliveryPassed: 0, deliveryGraded: 0, answerPassed, answerGraded: 1 });
const proposal = (overrides = {}) => ({
  id: 'proposal-1',
  status: 'completed',
  kind: 'revise',
  baseRevision: 3,
  baseDigest: 'sha256:base',
  payloadExpired: false,
  proposal: { files: [{ path: 'SKILL.md', content: 'Revised' }], reason: 'Ask for the order number first.', changedPaths: ['SKILL.md'], description: null, summary: null },
  missingInformation: [],
  exposedCaseIds: ['case-a', 'case-removed'],
  checks: null,
  comparison: {
    diff: { from: 'draft', to: 'draft', summary: { added: 0, removed: 0, modified: 1, unchanged: 0 }, files: [{ path: 'SKILL.md', status: 'modified', fromSha256: 'a', toSha256: 'b', fromText: 'Base', toText: 'Revised' }] },
    capabilities: { beforeDigest: 'sha256:base', afterDigest: 'sha256:proposal', changes: [{ path: 'SKILL.md', category: 'external_destination', name: 'https://example.test', change: 'added', before: null, after: 'sha256:url' }], scope: 'recognized_static_declarations', notice: 'Not a sandbox.' },
  },
  verification: null,
  ...overrides,
});
const diagnostic = { runId: 'run-1', status: 'completed', validity: 'diagnostic', validityReasons: ['assistance_exposure'], proposal: arm(1), base: arm(0), decision: { improvedCases: 1, regressedCases: 0, unchangedCases: 0, unmatchedCases: 0 }, deltaPercentagePoints: null };
const mount = (value, props = {}) => render(<AssistProposal skill={skill} proposal={value} beforeFiles={[{ path: 'SKILL.md', content: 'Base' }]} isStale={false} onApply={vi.fn()} {...props} />);

beforeEach(() => {
  vi.clearAllMocks();
  api.suite = { revision: 2, cases: [{ id: 'case-a', title: 'Refund amount', reviewed: true, checks: [] }] };
  api.run = null;
  api.setup = null;
});
afterEach(cleanup);

describe('revision proposal review', () => {
  it('shows the server diff, capability changes and an unverified notice, and saves only as a draft', () => {
    const onApply = vi.fn();
    mount(proposal(), { onApply });
    expect(screen.getByText('SKILL.md · modified')).toBeInTheDocument();
    expect(screen.getByTestId('diff')).toHaveTextContent('Base → Revised');
    expect(screen.getByText('1 permission change')).toBeInTheDocument();
    expect(screen.getByText(/SKILL\.md · external_destination/)).toBeInTheDocument();
    expect(screen.getByText(/Suggested from failing examples, not verified/)).toBeInTheDocument();
    expect(screen.getByText(/Nothing is published or promoted\. Saving only replaces your draft/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Apply to draft' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Save as draft' }));
    expect(onApply).toHaveBeenCalledTimes(1);
  });

  it('offers a confirmed check of the proposal against its base on the exposed cases still saved', () => {
    mount(proposal());
    expect(screen.getByText('Check this proposal')).toBeInTheDocument();
    expect(api.setup).toMatchObject({
      candidate: { kind: 'assist_proposal', proposalId: 'proposal-1', digest: 'sha256:proposal' },
      verification: { baseRevision: 3 },
      caseIds: ['case-a'],
      compact: true,
      skill,
    });
    // The original failing case that is no longer saved is disclosed, by count and by id, before any preview.
    const omitted = screen.getByText('1 of the 2 original failing test cases is no longer saved, so this check leaves it out.').closest('[role="alert"]');
    expect(omitted).toBeVisible();
    // IdentityChip shows an id's first 8 characters; the full id is one copy away.
    expect(within(omitted).getByText('case-rem…')).toBeInTheDocument();
    expect(within(omitted).getByRole('button', { name: 'Copy full Test case ID' })).toBeInTheDocument();
    expect(within(omitted).queryByText('case-a…')).not.toBeInTheDocument();
    expect(api.setup.suite).toBe(api.suite);
    expect(api.runHook).toHaveBeenCalledWith('skill', undefined);
  });

  it('discloses no omission while every original failing case is still saved', () => {
    api.suite = { revision: 2, cases: [{ id: 'case-a', title: 'Refund amount', reviewed: true, checks: [] }, { id: 'case-removed', title: 'Refund window', reviewed: true, checks: [] }] };
    mount(proposal());
    expect(api.setup.caseIds).toEqual(['case-a', 'case-removed']);
    expect(screen.queryByText(/no longer saved, so this check/)).not.toBeInTheDocument();
  });

  it('needs saved test cases to check the proposal', () => {
    api.suite = { revision: 2, cases: [] };
    mount(proposal());
    expect(screen.getByText(/no longer in the saved suite/)).toBeInTheDocument();
    // The one notice covers every case; it is not repeated as a partial omission.
    expect(screen.queryByText(/no longer saved, so this check/)).not.toBeInTheDocument();
    expect(api.setup).toBeNull();
  });

  it('says the proposal files are gone without offering a check', () => {
    const value = proposal();
    value.comparison.capabilities.afterDigest = undefined;
    mount(value);
    expect(screen.getByText('The proposal files are no longer available to check.')).toBeVisible();
    expect(screen.queryByText(/no longer saved, so this check/)).not.toBeInTheDocument();
    expect(api.setup).toBeNull();
  });

  it('refreshes the proposal when a check starts and again once it settles', () => {
    const onRefresh = vi.fn();
    api.run = { status: 'queued' };
    const view = mount(proposal(), { onRefresh });
    fireEvent.click(screen.getByRole('button', { name: 'Start check' }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/Check started/)).toBeInTheDocument();
    expect(api.runHook).toHaveBeenLastCalledWith('skill', 'run-1');
    const toggle = screen.getByRole('button', { name: 'Open check results' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Check results for run-1')).not.toBeInTheDocument();
    fireEvent.click(toggle);
    const results = screen.getByText('Check results for run-1');
    expect(screen.getByRole('button', { name: 'Hide check results' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('button', { name: 'Hide check results' })).toHaveAttribute('aria-controls', results.parentElement.id);
    api.run = { status: 'completed' };
    view.rerender(<AssistProposal skill={skill} proposal={proposal()} beforeFiles={[]} isStale={false} onApply={vi.fn()} onRefresh={onRefresh} />);
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it('reloads the per-version counts each time more attempts of a running check finish', () => {
    const onRefresh = vi.fn();
    const none = { planned: 1, completed: 0, routingPassed: 0, routingGraded: 0, deliveryPassed: 0, deliveryGraded: 0, answerPassed: 0, answerGraded: 0 };
    const running = (proposalArm) => proposal({ verification: { ...diagnostic, status: 'running', proposal: proposalArm, base: none, decision: { improvedCases: 0, regressedCases: 0, unchangedCases: 0, unmatchedCases: 1 } } });
    const show = (view, value) => view.rerender(<AssistProposal skill={skill} proposal={value} beforeFiles={[]} isStale={false} onApply={vi.fn()} onRefresh={onRefresh} />);
    api.run = { status: 'running', counts: { finished: 0, graded: 0 } };
    const view = mount(running(none), { onRefresh });
    expect(screen.getByText('Check in progress. Counts update as attempts finish.')).toBeInTheDocument();
    expect(screen.getByText(/^Proposal: answers passed 0 of 0 graded/)).toBeInTheDocument();
    expect(screen.queryByText(/improved ·/)).not.toBeInTheDocument();
    // The proposal was just read, so the first sight of the run reloads nothing.
    expect(onRefresh).not.toHaveBeenCalled();
    // An attempt finishes: the proposal is reloaded for its per-version counts.
    api.run = { status: 'running', counts: { finished: 1, graded: 1 } };
    show(view, running(none));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    // The reloaded counts show; the same progress does not reload again.
    show(view, running(arm(1)));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/^Proposal: answers passed 1 of 1 graded/)).toBeInTheDocument();
    expect(screen.getByText('Check in progress. Counts update as attempts finish.')).toBeInTheDocument();
    api.run = { status: 'running', counts: { finished: 2, graded: 2 } };
    show(view, running(arm(1)));
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it('reports raw diagnostic counts with no percentage delta', () => {
    api.run = { status: 'completed' };
    mount(proposal({ verification: diagnostic }));
    expect(api.setup).toBeNull();
    expect(screen.getByText(/^Proposal: answers passed 1 of 1 graded/)).toBeInTheDocument();
    expect(screen.getByText(/^Base draft r3: answers passed 0 of 1 graded/)).toBeInTheDocument();
    expect(screen.getByText('1 improved · 0 regressed or mixed · 0 unchanged · 0 unmatched')).toBeInTheDocument();
    // The server's reason codes read as words.
    expect(screen.getByText(/no answer delta is reported/).closest('[role="alert"]')).toHaveTextContent(
      'Diagnostic check: the result is not independent evidence of improvement, so no answer delta is reported. Why: these test cases were used to write the proposal.',
    );
    expect(document.body.textContent).not.toMatch(/percentage points|assistance_exposure/);
  });

  it('words a validity reason it does not know without showing the raw code', () => {
    mount(proposal({ verification: { ...diagnostic, validityReasons: ['assistance_exposure', 'future_reason'] } }));
    expect(screen.getByText(/no answer delta is reported/)).toHaveTextContent(/Why: these test cases were used to write the proposal; future reason\.$/);
    expect(document.body.textContent).not.toMatch(/future_reason/);
  });

  it('explains incomplete coverage without calling a reviewed check diagnostic', () => {
    mount(proposal({ verification: { ...diagnostic, validity: 'reviewed', validityReasons: [] } }));
    expect(screen.getByText('No answer delta is reported: not every selected test case has graded answers for both versions.')).toBeVisible();
    expect(screen.queryByText(/Diagnostic check:/)).not.toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/percentage points/);
  });

  it('shows the reducer delta only for a reviewed check, as a descriptive difference', () => {
    api.run = { status: 'completed' };
    mount(proposal({ verification: { ...diagnostic, validity: 'reviewed', validityReasons: [], deltaPercentagePoints: 50 } }));
    expect(screen.getByText('+50 percentage points against the base draft (descriptive answer difference)')).toBeInTheDocument();
    expect(screen.queryByText(/no answer delta/i)).not.toBeInTheDocument();
  });

  it('keeps other proposal kinds on the existing apply action without a check', () => {
    mount(proposal({ kind: 'draft', comparison: null }));
    expect(screen.getByRole('button', { name: 'Apply to draft' })).toBeInTheDocument();
    expect(screen.queryByText('Check this proposal')).not.toBeInTheDocument();
    expect(screen.getByTestId('diff')).toHaveTextContent('Base → Revised');
  });
});
