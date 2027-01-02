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

const NO_COUNTS = { loadsWithEvidence: 0, unmanagedReads: 0, droppedReads: 0, unmatchedEntries: 0, malformedLoads: 0 };
const COUNTS = { loadsWithEvidence: 12, unmanagedReads: 3, droppedReads: 1, unmatchedEntries: 2, malformedLoads: 1 };
const fileRow = (ordinal, path, overrides = {}) => ({
  versionId: V4,
  version: 4,
  file: { ordinal, path },
  loads: 9,
  traces: 7,
  failedRequests: { count: 1, rate: 1 / 7, denominator: 7 },
  lastSeen: '2026-11-17T11:00:00Z',
  links: {},
  ...overrides,
});
const READ = {
  rows: [fileRow(0, 'SKILL.md'), fileRow(3, 'references/api.md', { loads: 2, traces: 2 })],
  summary: { filesRead: COUNTS },
  nextCursor: null,
};

const answer = (value) => hooks.runtime.mockReturnValue(value);
const view = (props = {}) => renderRuntime(<FilesReadTable skillId={SKILL.id} versionId={V4} version={4} window="7d" {...props} />);
const section = () => document.querySelector('[data-section="files-read"]');
const filesTable = () => screen.getByRole('table', { name: 'Files read' });
const bodyRows = () => within(filesTable()).getAllByRole('row').slice(1);
const texts = (nodes) => [...nodes].map((node) => node.textContent);

beforeEach(() => {
  hooks.runtime.mockReset();
  answer(success(READ));
});
afterEach(cleanup);

describe('FilesReadTable', () => {
  it('reads one version grouped by file', () => {
    view({ projectIds: ['p1'] });
    expect(hooks.runtime).toHaveBeenCalledWith(SKILL.id, { window: '7d', projectIds: ['p1'], versionIds: [V4], groupBy: 'file', enabled: true });
  });

  it('makes no read and shows nothing without a version id', () => {
    view({ versionId: undefined });
    expect(hooks.runtime).toHaveBeenCalledWith(SKILL.id, expect.objectContaining({ versionIds: [], groupBy: 'file', enabled: false }));
    expect(section()).toBeNull();
  });

  it('lists published file names with their loads and traces', () => {
    view();
    expect(texts(within(filesTable()).getAllByRole('columnheader'))).toEqual(['File', 'Loads', 'Traces', 'Failed requests', 'Last loaded']);
    const [first, second] = bodyRows();
    expect(bodyRows()).toHaveLength(2);
    expect(texts(within(first).getAllByRole('cell')).slice(0, 3)).toEqual(['SKILL.md', '9', '7']);
    expect(texts(within(second).getAllByRole('cell')).slice(0, 3)).toEqual(['references/api.md', '2', '2']);
    expect(screen.getByText('Files of v4 read by agents, by published file name.')).toBeInTheDocument();
    expect(document.querySelector('[data-line="files-read-more"]')).toBeNull();
  });

  it('shows reads it could not name as counts only', () => {
    view();
    expect(texts(document.querySelectorAll('[data-line="files-read-note"]'))).toEqual([
      '3 reads of unmanaged files (outside the published version)',
      '1 read counted but not listed by the app',
      "2 reads didn't match the published files",
      "1 load reported files in a form that couldn't be read",
    ]);
  });

  it('ignores rows without a published file name', () => {
    answer(success({ ...READ, rows: [fileRow(0, 'SKILL.md'), fileRow(1, 'x', { file: null }), fileRow(2, 'y', { file: { ordinal: 2, path: 5 } })] }));
    view();
    expect(bodyRows()).toHaveLength(1);
    expect(within(filesTable()).getByText('SKILL.md')).toBeInTheDocument();
  });

  it('renders nothing when no load reported files read', () => {
    answer(success({ rows: [], summary: { filesRead: NO_COUNTS } }));
    view();
    expect(section()).toBeNull();
  });

  it('shows counts without a table when no read matched a published file', () => {
    answer(success({ rows: [], summary: { filesRead: { ...NO_COUNTS, unmatchedEntries: 4 } } }));
    view();
    expect(screen.getByRole('heading', { name: 'Files read' })).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'Files read' })).toBeNull();
    expect(screen.getByText("4 reads didn't match the published files")).toBeInTheDocument();
  });

  it('says when more files were read than one page shows', () => {
    answer(success({ ...READ, nextCursor: 'page-2' }));
    view();
    expect(document.querySelector('[data-line="files-read-more"]')).toHaveTextContent('Showing the files read in the most traces.');
  });

  it('has loading and error states', () => {
    answer(pending());
    view();
    expect(screen.getByRole('progressbar', { name: 'Loading files read' })).toBeInTheDocument();
    cleanup();

    const refetch = vi.fn(() => Promise.resolve());
    answer({ ...failure('runtime_read_too_large'), refetch });
    view();
    expect(within(section()).getByRole('heading', { name: 'Files read' })).toBeInTheDocument();
    expect(within(section()).getByRole('alert')).toHaveTextContent("Couldn't load the files read.");
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('says when the projects cannot be opened, without a retry', () => {
    answer(failure('project_not_readable', 403));
    view();
    expect(screen.getByRole('status')).toHaveTextContent("You can't open the projects where this skill is loaded. Ask a workspace admin for access.");
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('suggests a shorter window when the read runs too long', () => {
    answer(failure('runtime_read_budget_exceeded'));
    view();
    expect(screen.getByRole('alert')).toHaveTextContent('This took too long. Try a shorter window.');
  });

  it('renders no retired runtime word', () => {
    view();
    expect(forbiddenRuntimeWords(document.body.textContent)).toEqual([]);
  });
});

describe('filesReadNotes', () => {
  it('lists only non-zero counts', () => {
    expect(filesReadNotes({ filesRead: { ...NO_COUNTS, droppedReads: 2 } })).toEqual(['2 reads counted but not listed by the app']);
    expect(filesReadNotes({})).toEqual([]);
    expect(filesReadNotes(undefined)).toEqual([]);
  });
});
