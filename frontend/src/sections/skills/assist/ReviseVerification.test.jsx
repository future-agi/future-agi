import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import AssistProposal from './AssistProposal';

const fake = vi.hoisted(() => ({ suite: null, suiteLoading: false, suiteError: false, suiteRetry: vi.fn(), run: null, setupProps: null, runArgs: vi.fn() }));

vi.mock('src/api/skills/testing', () => ({
  isActiveSkillJob: (status) => ['queued', 'running', 'cancelling'].includes(status),
  useSkillTestSuite: () => ({ data: fake.suite, isLoading: fake.suiteLoading, isError: fake.suiteError, refetch: fake.suiteRetry }),
  useSkillTestRun: (...args) => {
    fake.runArgs(...args);
    return { data: fake.run };
  },
}));
vi.mock('src/sections/skills/components/TextDiff', () => ({ default: ({ fromText, toText }) => <div data-testid="file-diff">{`${fromText} → ${toText}`}</div> }));
vi.mock('../tests/TestRunSetup', () => ({
  default: (props) => {
    fake.setupProps = props;
    return <button type="button" onClick={() => props.onStarted({ id: 'run-1', status: 'queued' })}>Start the check</button>;
  },
}));
vi.mock('../tests/TestRunResults', () => ({ default: ({ runId }) => <div>{`Results of ${runId}`}</div> }));

const skill = { id: 'skill', name: 'refund-policy', labels: [], permissions: { canRunTests: true } };
const counts = (answerPassed, extra = {}) => ({ planned: 1, completed: 1, routingPassed: 1, routingGraded: 1, deliveryPassed: 0, deliveryGraded: 0, answerPassed, answerGraded: 1, ...extra });
const revision = (overrides = {}) => ({
  id: 'proposal-1',
  status: 'completed',
  kind: 'revise',
  baseRevision: 3,
  baseDigest: 'sha256:base',
  payloadExpired: false,
  proposal: { files: [{ path: 'SKILL.md', content: 'Revised' }], reason: 'Ask for the order number first.', changedPaths: ['SKILL.md'], description: null, summary: null },
  missingInformation: [],
  exposedCaseIds: ['case-a', 'case-gone'],
  checks: null,
  comparison: {
    diff: {
      from: 'draft',
      to: 'draft',
      summary: { added: 0, removed: 0, modified: 1, unchanged: 1 },
      files: [
        { path: 'SKILL.md', status: 'modified', fromSha256: 'a', toSha256: 'b', fromText: 'Base', toText: 'Revised' },
        { path: 'notes.md', status: 'unchanged', fromSha256: 'c', toSha256: 'c', fromText: 'Same', toText: 'Same' },
      ],
    },
    capabilities: { beforeDigest: 'sha256:base', afterDigest: 'sha256:proposal', changes: [{ path: 'SKILL.md', category: 'external_destination', name: 'https://example.test', change: 'added', before: null, after: 'sha256:url' }], scope: 'recognized_static_declarations', notice: 'Not a sandbox.' },
  },
  verification: null,
  ...overrides,
});
const diagnosticCheck = { runId: 'run-1', status: 'completed', validity: 'diagnostic', validityReasons: ['assistance_exposure'], proposal: counts(1), base: counts(0), decision: { improvedCases: 1, regressedCases: 0, unchangedCases: 0, unmatchedCases: 0 }, deltaPercentagePoints: null };
const reviewedCheck = { ...diagnosticCheck, validity: 'reviewed', validityReasons: [] };
const show = (value, props = {}) => render(<AssistProposal skill={skill} proposal={value} beforeFiles={[{ path: 'SKILL.md', content: 'Base' }]} isStale={false} onApply={vi.fn()} {...props} />);
const reshow = (view, value, onRefresh) => view.rerender(<AssistProposal skill={skill} proposal={value} beforeFiles={[]} isStale={false} onApply={vi.fn()} onRefresh={onRefresh} />);

beforeEach(() => {
  vi.clearAllMocks();
  fake.suite = { revision: 2, cases: [{ id: 'case-a', title: 'Refund amount', reviewed: true, checks: [] }] };
  fake.suiteLoading = false;
  fake.suiteError = false;
  fake.run = null;
  fake.setupProps = null;
});
afterEach(cleanup);

it('reviews a revision through the server diff and permission changes, and only saves it as a draft', () => {
  const onApply = vi.fn();
  show(revision(), { onApply });
  expect(screen.getByText('SKILL.md · modified')).toBeInTheDocument();
  expect(screen.getByTestId('file-diff')).toHaveTextContent('Base → Revised');
  expect(screen.queryByText(/notes\.md/)).not.toBeInTheDocument();
  expect(screen.getByText('Permission changes')).toBeInTheDocument();
  expect(screen.getByText('1 permission change')).toBeInTheDocument();
  expect(screen.getByText(/SKILL\.md · external_destination/)).toBeInTheDocument();
  expect(screen.getByText(/^Suggested from failing examples, not verified\. The 2 selected test cases are now marked as used in assistance/)).toBeInTheDocument();
  expect(screen.getByText('Nothing is published or promoted. Saving only replaces your draft with these files.')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Apply to draft' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Save as draft' }));
  expect(onApply).toHaveBeenCalledTimes(1);
});

it('offers a confirmed check against the base on the failing cases still saved, naming the one left out', () => {
  show(revision());
  expect(screen.getByText('Check this proposal')).toBeInTheDocument();
  expect(fake.setupProps).toMatchObject({ skill, caseIds: ['case-a'], compact: true, candidate: { kind: 'assist_proposal', proposalId: 'proposal-1', digest: 'sha256:proposal' }, verification: { baseRevision: 3 } });
  expect(fake.setupProps.suite).toBe(fake.suite);
  expect(fake.runArgs).toHaveBeenCalledWith('skill', undefined);
  // The case that left the suite is disclosed by count and by id before any preview is asked for.
  const notice = screen.getByText('1 of the 2 original failing test cases is no longer saved, so this check leaves it out.').closest('[role="alert"]');
  expect(notice).toBeVisible();
  // IdentityChip shows the first 8 characters of an id and copies the full value.
  expect(within(notice).getByText('case-gon…')).toBeInTheDocument();
  expect(within(notice).getByRole('button', { name: 'Copy full Test case ID' })).toBeInTheDocument();
  expect(within(notice).queryByText('case-a…')).not.toBeInTheDocument();
});

it('names no omission while every original failing case is still saved', () => {
  fake.suite = { revision: 2, cases: [{ id: 'case-a', title: 'Refund amount', reviewed: true, checks: [] }, { id: 'case-gone', title: 'Refund window', reviewed: true, checks: [] }] };
  show(revision());
  expect(fake.setupProps.caseIds).toEqual(['case-a', 'case-gone']);
  expect(screen.queryByText(/no longer saved, so this check/)).not.toBeInTheDocument();
});

it('asks for saved test cases when none of the failing cases remain', () => {
  fake.suite = { revision: 2, cases: [] };
  show(revision());
  expect(screen.getByText('The failing test cases are no longer in the saved suite. A check needs saved test cases.')).toBeInTheDocument();
  // That one notice covers every case, so the partial-omission warning does not repeat it.
  expect(screen.queryByText(/no longer saved, so this check/)).not.toBeInTheDocument();
  expect(fake.setupProps).toBeNull();
});

it('says the proposal files are gone without offering a check', () => {
  const value = revision();
  value.comparison.capabilities.afterDigest = undefined;
  show(value);
  expect(screen.getByText('The proposal files are no longer available to check.')).toBeVisible();
  expect(screen.queryByText(/no longer saved, so this check/)).not.toBeInTheDocument();
  expect(fake.setupProps).toBeNull();
});

it('waits for the saved suite and offers a retry when it cannot be read', () => {
  fake.suite = undefined;
  fake.suiteLoading = true;
  const view = show(revision());
  expect(screen.getByRole('progressbar', { name: 'Loading saved test cases' })).toBeInTheDocument();
  expect(fake.setupProps).toBeNull();
  fake.suiteLoading = false;
  fake.suiteError = true;
  reshow(view, revision());
  expect(screen.getByText('Could not load saved test cases')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(fake.suiteRetry).toHaveBeenCalledTimes(1);
  expect(fake.setupProps).toBeNull();
});

it('reloads the proposal when a check starts and once more when it settles', () => {
  const onRefresh = vi.fn();
  fake.run = { status: 'queued' };
  const view = show(revision(), { onRefresh });
  fireEvent.click(screen.getByRole('button', { name: 'Start the check' }));
  expect(onRefresh).toHaveBeenCalledTimes(1);
  expect(screen.getByText('Check started. Its counts appear here as it runs.')).toBeInTheDocument();
  expect(fake.runArgs).toHaveBeenLastCalledWith('skill', 'run-1');
  const toggle = screen.getByRole('button', { name: 'Open check results' });
  expect(toggle).toHaveAttribute('aria-expanded', 'false');
  expect(toggle).not.toHaveAttribute('aria-controls');
  expect(screen.queryByText('Results of run-1')).not.toBeInTheDocument();
  fireEvent.click(toggle);
  const results = screen.getByText('Results of run-1');
  const hide = screen.getByRole('button', { name: 'Hide check results' });
  expect(hide).toHaveAttribute('aria-expanded', 'true');
  expect(hide).toHaveAttribute('aria-controls', results.parentElement.id);
  fake.run = { status: 'completed' };
  reshow(view, revision(), onRefresh);
  expect(onRefresh).toHaveBeenCalledTimes(2);
  // The same settled state does not reload again.
  reshow(view, revision(), onRefresh);
  expect(onRefresh).toHaveBeenCalledTimes(2);
});

it('reloads the per-version counts each time more attempts of a running check finish', () => {
  const onRefresh = vi.fn();
  const nothingYet = counts(0, { completed: 0, routingPassed: 0, routingGraded: 0, answerGraded: 0 });
  const inProgress = (proposalSide) => revision({ verification: { ...diagnosticCheck, status: 'running', proposal: proposalSide, base: nothingYet, decision: { improvedCases: 0, regressedCases: 0, unchangedCases: 0, unmatchedCases: 1 } } });
  fake.run = { status: 'running', counts: { finished: 0, graded: 0 } };
  const view = show(inProgress(nothingYet), { onRefresh });
  expect(screen.getByText('Check in progress. Counts update as attempts finish.')).toBeInTheDocument();
  expect(screen.getByText(/^Proposal: answers passed 0 of 0 graded/)).toBeInTheDocument();
  expect(screen.queryByText(/ improved · /)).not.toBeInTheDocument();
  // The proposal was just read, so first sight of the run reloads nothing.
  expect(onRefresh).not.toHaveBeenCalled();
  fake.run = { status: 'running', counts: { finished: 1, graded: 1 } };
  reshow(view, inProgress(nothingYet), onRefresh);
  expect(onRefresh).toHaveBeenCalledTimes(1);
  // The reloaded counts show, and unchanged progress does not reload again.
  reshow(view, inProgress(counts(1)), onRefresh);
  expect(onRefresh).toHaveBeenCalledTimes(1);
  expect(screen.getByText(/^Proposal: answers passed 1 of 1 graded/)).toBeInTheDocument();
  fake.run = { status: 'running', counts: { finished: 2, graded: 2 } };
  reshow(view, inProgress(counts(1)), onRefresh);
  expect(onRefresh).toHaveBeenCalledTimes(2);
});

it('reports the raw counts of a diagnostic check and why no delta is given', () => {
  fake.run = { status: 'completed' };
  show(revision({ verification: diagnosticCheck }));
  expect(fake.setupProps).toBeNull();
  expect(screen.getByText('Proposal: answers passed 1 of 1 graded · selection passed 1 of 1 · delivery passed 0 of 0 · 1 of 1 attempts completed')).toBeInTheDocument();
  expect(screen.getByText(/^Base draft r3: answers passed 0 of 1 graded/)).toBeInTheDocument();
  expect(screen.getByText('1 improved · 0 regressed or mixed · 0 unchanged · 0 unmatched')).toBeInTheDocument();
  // Reason codes from the server read as words.
  expect(screen.getByText(/^Diagnostic check:/).closest('[role="alert"]')).toHaveTextContent(
    'Diagnostic check: the result is not independent evidence of improvement, so no answer delta is reported. Why: these test cases were used to write the proposal.',
  );
  expect(document.body.textContent).not.toMatch(/percentage points|assistance_exposure/);
});

it('words a validity reason it does not know instead of showing the code', () => {
  show(revision({ verification: { ...diagnosticCheck, validityReasons: ['assistance_exposure', 'future_reason'] } }));
  expect(screen.getByText(/^Diagnostic check:/)).toHaveTextContent(/Why: these test cases were used to write the proposal; future reason\.$/);
  expect(document.body.textContent).not.toMatch(/future_reason/);
});

it('treats a reviewed check with no server delta as incomplete coverage rather than a diagnostic', () => {
  show(revision({ verification: reviewedCheck }));
  expect(screen.getByText('No answer delta is reported: not every selected test case has graded answers for both versions.')).toBeVisible();
  expect(screen.queryByText(/not independent evidence/)).toBeNull();
  expect(screen.queryByText(/percentage points against/)).toBeNull();
});

it('shows the server delta of a reviewed check as a descriptive difference', () => {
  fake.run = { status: 'completed' };
  show(revision({ verification: { ...reviewedCheck, deltaPercentagePoints: 50 } }));
  expect(screen.getByText('+50 percentage points against the base draft (descriptive answer difference)')).toBeInTheDocument();
  expect(screen.queryByText(/no answer delta/i)).not.toBeInTheDocument();
});

it('keeps the sign of a negative server delta', () => {
  show(revision({ verification: { ...reviewedCheck, deltaPercentagePoints: -25 } }));
  expect(screen.getByText('-25 percentage points against the base draft (descriptive answer difference)')).toBeInTheDocument();
});

it('leaves other proposal kinds on the apply action with a local diff and no check', () => {
  show(revision({ kind: 'draft', comparison: null }));
  expect(screen.getByRole('button', { name: 'Apply to draft' })).toBeInTheDocument();
  expect(screen.queryByText('Check this proposal')).not.toBeInTheDocument();
  expect(screen.queryByText('Permission changes')).not.toBeInTheDocument();
  expect(screen.getByTestId('file-diff')).toHaveTextContent('Base → Revised');
  expect(screen.getByText('Nothing is published or promoted. Applying a proposal only changes your draft.')).toBeInTheDocument();
  expect(fake.runArgs).not.toHaveBeenCalled();
});
