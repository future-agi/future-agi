import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import { getContractedApiMethods } from 'src/api/contracts/api-surface';
import ProductionMoveCard from './ProductionMoveCard';
import { setSkillTracesOverride } from './skillTracesFlag';
import { MOVE, NOW, SKILL, V3, V4, renderRuntime, success } from './__tests__/fixtures';

// Integration check against the shipped, generated API contract. Route
// availability is deliberately not mocked: the card and the dialog read the
// real contract. This stays red until the contract is regenerated from a
// backend that serves the rollback routes (`yarn contracts:generate`), so a
// build cannot ship a rollback action that silently falls back to the
// Versions tab.
const ROLLBACK_ROUTE = '/model-hub/skills/{skill_id}/labels/{label}/rollback/';
const RECEIPT_ROUTE = '/model-hub/skills/{skill_id}/labels/{label}/rollback/receipts/{operation_key}/';

const hooks = vi.hoisted(() => ({ comparison: vi.fn(), series: vi.fn(), preview: vi.fn() }));
vi.mock('src/api/skills/runtime', async (importOriginal) => ({
  ...(await importOriginal()),
  useSkillComparison: hooks.comparison,
  useSkillRuntimeSeries: hooks.series,
}));
// Only the network reads behind the dialog are replaced, never the route guard.
vi.mock('src/api/skills/rollback', () => ({
  useLabelRollbackPreview: hooks.preview,
  useRollbackLabel: () => ({ mutateAsync: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
  useCheckRollbackOutcome: () => ({ mutateAsync: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
  useRollbackSubmission: () => ({ read: () => null, keep: vi.fn(), clear: vi.fn() }),
}));
vi.mock('src/api/skills/review-authoring', () => ({
  useReviewOptions: () => ({ data: undefined, isLoading: false, error: null, refetch: vi.fn() }),
}));
vi.mock('src/components/iconify', () => ({ default: () => null }));
vi.mock('notistack', async (load) => ({ ...(await load()), enqueueSnackbar: vi.fn() }));

const PREVIEW = {
  eventId: 'event-1',
  label: 'production',
  isProtected: false,
  path: 'label_move',
  from: { version: 4, versionId: V4, digest: `sha256:${'4'.repeat(64)}` },
  to: { version: 3, versionId: V3, digest: `sha256:${'3'.repeat(64)}` },
  expectedVersion: 4,
  releaseRevision: 7,
  consequence: null,
  canRollback: true,
  reason: null,
  release: null,
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  setSkillTracesOverride(true);
  hooks.series.mockReturnValue(success({ series: [] }));
  hooks.preview.mockReturnValue({ data: PREVIEW, isPending: false, isError: false, fetchStatus: 'idle', error: null, refetch: vi.fn() });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  setSkillTracesOverride(null);
});

describe('rollback against the generated contract', () => {
  it('advertises the preview, the send and the status read', () => {
    expect(getContractedApiMethods(ROLLBACK_ROUTE)).toEqual(expect.arrayContaining(['get', 'post']));
    expect(getContractedApiMethods(RECEIPT_ROUTE)).toEqual(expect.arrayContaining(['get']));
  });

  it('opens the rollback preview from a regressed move, not the Versions tab', () => {
    const onRollback = vi.fn();
    hooks.comparison.mockReturnValue(success({ ...MOVE, complete: true, soFar: false, verdict: 'worse' }));
    renderRuntime(<ProductionMoveCard skillId={SKILL.id} eventId="event-1" onRollback={onRollback} />);
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    expect(onRollback).not.toHaveBeenCalled();
    expect(hooks.preview).toHaveBeenLastCalledWith(SKILL.id, { label: 'production', eventId: 'event-1' });
    expect(screen.getByText('Production points to v4. Rolling back points it to v3 again.')).toBeInTheDocument();
  });
});
