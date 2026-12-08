import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, within } from '@testing-library/react';
import FilesReadTable, { filesReadNotes } from './FilesReadTable';
import { forbiddenRuntimeWords } from './runtimeCopy';
import { SKILL, V4, failure, pending, renderRuntime, success } from './__tests__/fixtures';

const hooks = vi.hoisted(() => ({ runtime: vi.fn() }));
vi.mock('src/api/skills/runtime', async (importOriginal) => ({
  ...(await importOriginal()),
  useSkillRuntime: hooks.runtime,
}));
vi.mock('src/components/iconify', () => ({ default: () => null }));

const EVIDENCE = { loadsWithEvidence: 12, unmanagedReads: 3, droppedReads: 1, unmatchedEntries: 2, malformedLoads: 1 };
const row = (ordinal, path, extra = {}) => ({
  versionId: V4,
  version: 4,
  traces: 7,
  loads: 9,
  failedRequests: { count: 1, rate: 1 / 7, denominator: 7 },
  lastSeen: '2026-11-17T11:00:00Z',
  file: { ordinal, path },
  links: {},
  ...extra,
});
const FILES = { rows: [row(0, 'SKILL.md'), row(3, 'references/api.md', { traces: 2, loads: 2 })], summary: { filesRead: EVIDENCE }, nextCursor: null };
const show = (props = {}) => renderRuntime(<FilesReadTable skillId={SKILL.id} versionId={V4} version={4} window="7d" {...props} />);

beforeEach(() => {
  hooks.runtime.mockReturnValue(success(FILES));
});
afterEach(cleanup);

describe('FilesReadTable', () => {
  it('reads one version grouped by file', () => {
    show({ projectIds: ['p1'] });
    expect(hooks.runtime).toHaveBeenCalledWith(SKILL.id, {
      window: '7d',
      projectIds: ['p1'],
      versionIds: [V4],
      groupBy: 'file',
      enabled: true,
    });
  });

  it('lists published file names with their loads and traces', () => {
    show();
    const table = screen.getByRole('table', { name: 'Files read' });
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText('SKILL.md')).toBeInTheDocument();
    expect(within(rows[0]).getByText('9')).toBeInTheDocument();
    expect(within(rows[1]).getByText('references/api.md')).toBeInTheDocument();
    expect(screen.getByText('Files of v4 read by agents, by published file name.')).toBeInTheDocument();
  });

  it('shows reads it could not name as counts only', () => {
    show();
    expect(screen.getByText('3 reads of unmanaged files (outside the published version)')).toBeInTheDocument();
    expect(screen.getByText('1 read counted but not listed by the app')).toBeInTheDocument();
    expect(screen.getByText("2 reads didn't match the published files")).toBeInTheDocument();
    expect(screen.getByText("1 load reported files in a form that couldn't be read")).toBeInTheDocument();
  });

  it('ignores rows without a published file name', () => {
    hooks.runtime.mockReturnValue(success({ ...FILES, rows: [row(0, 'SKILL.md'), { ...row(1, 'x'), file: null }, { ...row(2, 'y'), file: { ordinal: 2, path: 5 } }] }));
    show();
    expect(within(screen.getByRole('table', { name: 'Files read' })).getAllByRole('row')).toHaveLength(2);
  });

  it('renders nothing when no load reported files read', () => {
    hooks.runtime.mockReturnValue(success({ rows: [], summary: { filesRead: { loadsWithEvidence: 0, unmanagedReads: 0, droppedReads: 0, unmatchedEntries: 0, malformedLoads: 0 } } }));
    show();
    expect(document.querySelector('[data-section="files-read"]')).toBeNull();
  });

  it('shows counts without a table when no read matched a published file', () => {
    hooks.runtime.mockReturnValue(success({ rows: [], summary: { filesRead: { ...EVIDENCE, unmatchedEntries: 4 } } }));
    show();
    expect(screen.queryByRole('table', { name: 'Files read' })).not.toBeInTheDocument();
    expect(screen.getByText("4 reads didn't match the published files")).toBeInTheDocument();
  });

  it('says when more files were read than one page shows', () => {
    hooks.runtime.mockReturnValue(success({ ...FILES, nextCursor: 'page-2' }));
    show();
    expect(screen.getByText('Showing the files read in the most traces.')).toBeInTheDocument();
  });

  it('has loading and error states', () => {
    hooks.runtime.mockReturnValue(pending());
    show();
    expect(screen.getByRole('progressbar', { name: 'Loading files read' })).toBeInTheDocument();
    cleanup();
    const refetch = vi.fn(() => Promise.resolve());
    hooks.runtime.mockReturnValue({ ...failure('runtime_read_too_large'), refetch });
    show();
    expect(screen.getByRole('heading', { name: 'Files read' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent("Couldn't load the files read.");
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('says when the projects cannot be opened, without a retry', () => {
    hooks.runtime.mockReturnValue(failure('project_not_readable', 403));
    show();
    expect(screen.getByRole('status')).toHaveTextContent("You can't open the projects where this skill is loaded. Ask a workspace admin for access.");
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });

  it('suggests a shorter window when the read runs too long', () => {
    hooks.runtime.mockReturnValue(failure('runtime_read_budget_exceeded'));
    show();
    expect(screen.getByRole('alert')).toHaveTextContent('This took too long. Try a shorter window.');
  });

  it('renders no retired runtime word', () => {
    show();
    expect(forbiddenRuntimeWords(document.body.textContent)).toEqual([]);
  });
});

describe('filesReadNotes', () => {
  it('lists only non-zero counts', () => {
    expect(filesReadNotes({ filesRead: { unmanagedReads: 0, droppedReads: 2, unmatchedEntries: 0, malformedLoads: 0 } })).toEqual([
      '2 reads counted but not listed by the app',
    ]);
    expect(filesReadNotes(undefined)).toEqual([]);
  });
});
