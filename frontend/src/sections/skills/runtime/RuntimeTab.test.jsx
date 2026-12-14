/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, within } from '@testing-library/react';
import TabWithData from './__tests__/RuntimeTabHarness';
import { ERROR_TYPE_DETAIL, errorTypeName, failedLoadChip, viaName } from './runtimeCopy';
import { setSkillTracesOverride } from './skillTracesFlag';
import { MOVE, NOW, RUNTIME, SKILL, V4, failure, pending, renderRuntime, success } from './__tests__/fixtures';

const hooks = vi.hoisted(() => ({ runtime: vi.fn(), comparison: vi.fn(), series: vi.fn(), agent: vi.fn() }));
vi.mock('src/api/skills/runtime', async (importOriginal) => ({
  ...(await importOriginal()),
  useSkillRuntime: hooks.runtime,
  useSkillComparison: hooks.comparison,
  useSkillRuntimeSeries: hooks.series,
  useRuntimeAgent: hooks.agent,
}));
vi.mock('src/sections/skills/governance/AdoptionPanel', () => ({
  AuthorizedProjectPicker: ({ label }) => <div role="group" aria-label={label} />,
}));
vi.mock('src/components/iconify', () => ({ default: () => null }));
vi.mock('notistack', async (load) => ({ ...(await load()), enqueueSnackbar: vi.fn() }));

// The tab as the skill page mounts it: for SKILL, with its data hook reading.
const tab = () => <TabWithData productionVersion={4} viewingVersion={4} />;
const show = (options) => renderRuntime(tab(), options);
const lastRead = () => hooks.runtime.mock.calls.at(-1);
const before = (a, b) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  setSkillTracesOverride(true);
  hooks.runtime.mockReturnValue(success(RUNTIME));
  hooks.comparison.mockReturnValue(success(MOVE));
  hooks.series.mockReturnValue(success({ series: [] }));
  hooks.agent.mockReturnValue(success({ agent: null, rows: [] }));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  setSkillTracesOverride(null);
});

describe('RuntimeTab', () => {
  it('shows one setup action rather than an empty project picker when the workspace has no tracing project', () => {
    hooks.runtime.mockReturnValue(success({ ...RUNTIME, rows: [], failedLoads: null, mismatch: null, diagnosis: { state: 'no_tracing_project' } }));
    show();
    expect(screen.getAllByRole('link', { name: 'Set up tracing' })).toHaveLength(1);
    expect(screen.queryByRole('group', { name: 'Projects' })).toBeNull();
    expect(screen.queryByRole('combobox', { name: 'Window' })).toBeNull();
  });

  it('shows failed loads, the contents warning, the lead, the strip, the table and About this data, in that order', () => {
    show();
    const failed = document.querySelector('[data-line="failed-loads"]');
    const contents = document.querySelector('[data-line="contents-mismatch"]');
    const lead = document.querySelector('[data-line="lead"]');
    const table = screen.getByRole('table', { name: 'Loaded by' });
    const about = screen.getByRole('button', { name: 'About this data' });
    expect(failed).toHaveTextContent('14 loads of refund-policy failed in the last 7 days (12 integrity, 2 authorization).');
    expect(failed).toHaveTextContent('Matched by the name the app reported.');
    expect(contents).toHaveTextContent("31 loads had contents that don't match the published version. They're left out of the numbers below.");
    expect(lead).toHaveTextContent('refund-policy is loaded by 3 agents in 2 projects. On the 1 agent that loaded both versions, failed requests are 2.1% on v4 and 0.8% on v3.');
    expect([failed, contents, lead, table, about].every((node, index, all) => index === 0 || before(all[index - 1], node))).toBe(true);
    expect(screen.getByText('Cost per trace', { selector: 'dt' })).toBeInTheDocument();
  });

  it('has one window control, defaulting to 7 days, and no Version filter', () => {
    show();
    expect(screen.getAllByRole('combobox')).toHaveLength(1);
    expect(screen.getByRole('combobox', { name: 'Window' })).toHaveTextContent('7 days');
    expect(screen.getByRole('group', { name: 'Projects' })).toBeInTheDocument();
    expect(lastRead()).toEqual([SKILL.id, { window: '7d', projectIds: [], cursor: undefined, enabled: true }]);
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Window' }));
    fireEvent.click(screen.getByRole('option', { name: '24 hours' }));
    expect(lastRead()).toEqual([SKILL.id, { window: '24h', projectIds: [], cursor: undefined, enabled: true }]);
  });

  it('opens the move card named in the URL, before the table', () => {
    show({ route: '/dashboard/skills/skill-a?tab=runtime&move=event-1&window=6h' });
    expect(hooks.comparison).toHaveBeenCalledWith(SKILL.id, { eventId: 'event-1', window: '6h', projectIds: [], cursor: undefined });
    const card = document.querySelector('[data-card="move"]');
    expect(before(card, screen.getByRole('table', { name: 'Loaded by' }))).toBe(true);
  });

  it('shows the latest production move in the window without a URL', () => {
    hooks.runtime.mockReturnValue(success({ ...RUNTIME, move: { eventId: 'event-9', verdict: 'watching' } }));
    show();
    expect(hooks.comparison).toHaveBeenCalledWith(SKILL.id, { eventId: 'event-9', window: '24h', projectIds: [], cursor: undefined });
  });

  it('replaces the lead, strip and table with the diagnosis when nothing loaded', () => {
    hooks.runtime.mockReturnValue(success({ ...RUNTIME, rows: [], failedLoads: null, mismatch: null, diagnosis: { state: 'awaiting_loads', consumers: [{ label: 'k', channel: 'sdk', canRecord: true }] } }));
    show();
    expect(screen.getByText('No loads recorded')).toBeInTheDocument();
    expect(screen.getByText('Consumers can record loads, but none arrived in this window.')).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'Loaded by' })).not.toBeInTheDocument();
    expect(document.querySelector('[data-line="lead"]')).toBeNull();
  });

  it('names the selected window in the fetch diagnosis', () => {
    hooks.runtime.mockReturnValue(success({ ...RUNTIME, rows: [], failedLoads: null, mismatch: null, diagnosis: { state: 'sdk_cannot_record', minSdkVersion: '1.4.0', consumers: [{ label: 'k', channel: 'sdk', sdkVersion: '0.9.2', tracingMode: 'on', canRecord: false }] } }));
    show();
    expect(screen.getByText('1 consumer fetched this skill in the last 7 days. None can record loads: they use an SDK older than 1.4.0.')).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Window' }));
    fireEvent.click(screen.getByRole('option', { name: '30 days' }));
    expect(screen.getByText('1 consumer fetched this skill in the last 30 days. None can record loads: they use an SDK older than 1.4.0.')).toBeInTheDocument();
    expect(screen.queryByText(/in the last 7 days/)).not.toBeInTheDocument();
  });

  it('opens the agent panel from an agent row', () => {
    show();
    fireEvent.click(screen.getByText('refund-agent').closest('tr'));
    expect(screen.getByRole('dialog', { name: 'refund-agent' })).toBeInTheDocument();
    expect(hooks.agent).toHaveBeenLastCalledWith(expect.objectContaining({ projectId: 'p1', agent: 'refund-agent', window: '7d', enabled: true }));
  });

  it('withholds retained rows through a denial and a later failure until a read succeeds', () => {
    const page = { ...RUNTIME, nextCursor: 'page-two' };
    const deniedCopy = "You can't open the projects where this skill is loaded. Ask a workspace admin for access.";
    const nextButton = () => screen.queryByRole('button', { name: 'Next page' });
    hooks.runtime.mockReturnValue(success(page));
    const rendered = show();
    const readReturns = (state) => {
      hooks.runtime.mockReturnValue(state);
      rendered.update(tab());
    };
    const expectWithheld = () => {
      expect(screen.getByRole('group', { name: 'Projects' })).toBeInTheDocument();
      expect(screen.queryByRole('table', { name: 'Loaded by' })).not.toBeInTheDocument();
      expect(screen.queryByText('Cost per trace')).not.toBeInTheDocument();
      expect(screen.queryAllByRole('link')).toHaveLength(0);
      expect(nextButton()).not.toBeInTheDocument();
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    };
    expect(nextButton()).not.toBeDisabled();
    fireEvent.click(within(screen.getByRole('table', { name: 'Loaded by' })).getByText('refund-agent').closest('tr'));
    expect(within(screen.getByRole('dialog')).getByRole('heading', { name: 'refund-agent' })).toBeInTheDocument();

    // The app's axios instance rejects with the body plus `statusCode`, and
    // React Query keeps the last page on the failed result.
    readReturns({ ...success(page), isSuccess: false, isError: true, error: { statusCode: 403 } });
    expect(screen.getByText(deniedCopy)).toBeVisible();
    expectWithheld();

    readReturns({ ...failure('runtime_read_unavailable', 503), data: page });
    expect(screen.getAllByRole('button', { name: /Retry/ })).toHaveLength(1);
    expectWithheld();

    readReturns(success(page));
    expect(within(screen.getByRole('table', { name: 'Loaded by' })).getByText('refund-agent')).toBeInTheDocument();
    expect(nextButton()).not.toBeDisabled();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('reports unreadable projects as a count only', () => {
    show();
    expect(screen.getByText("1 project you can't open isn't included.")).toBeInTheDocument();
  });

  it('names loads whose installed files changed on disk in the failed-loads line', () => {
    hooks.runtime.mockReturnValue(success({ ...RUNTIME, failedLoads: { ...RUNTIME.failedLoads, total: 17, byErrorType: { integrity: 12, local_modification: 3, authorization: 2 } } }));
    show();
    expect(document.querySelector('[data-line="failed-loads"]'))
      .toHaveTextContent('17 loads of refund-policy failed in the last 7 days (12 integrity, 3 changed on disk, 2 authorization).');
  });

  it('has copy for the local_modification error type and the host via values', () => {
    expect(errorTypeName('local_modification')).toBe('changed on disk');
    expect(ERROR_TYPE_DETAIL.local_modification).toBe('changed on disk');
    expect(failedLoadChip('refund-policy', 'local_modification')).toBe('refund-policy · load failed · changed on disk');
    expect(errorTypeName('something_new')).toBe('other');
    expect(failedLoadChip('refund-policy', 'something_new')).toBe('refund-policy · load failed · other error');
    expect(viaName('host.claude-code')).toBe('Claude Code');
    expect(viaName('host.codex')).toBe('Codex');
    expect(viaName('sdk.read_file')).toBe('sdk.read_file');
  });

  it.each([
    ['loading', pending(), () => expect(screen.getByRole('progressbar', { name: 'Loading runtime data' })).toBeInTheDocument()],
    ['error', failure('runtime_read_unavailable'), () => {
      expect(screen.getByText('Could not load runtime data. Your skill and versions are unchanged.')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /Retry/ })).toBeInTheDocument();
    }],
    ['slow', failure('runtime_read_budget_exceeded'), () => expect(screen.getByText('This took too long. Try a shorter window.')).toBeInTheDocument()],
    ['denied', failure('project_not_readable', 403), () => expect(screen.getByText("You can't open the projects where this skill is loaded. Ask a workspace admin for access.")).toBeInTheDocument()],
  ])('has a %s state', (_name, value, check) => {
    hooks.runtime.mockReturnValue(value);
    show();
    check();
    expect(screen.queryByRole('table', { name: 'Loaded by' })).not.toBeInTheDocument();
  });

  it('renders in dark mode with theme tokens', () => {
    show({ mode: 'dark' });
    expect(within(screen.getByRole('table', { name: 'Loaded by' })).getByText('refund-agent')).toBeInTheDocument();
  });

  describe('Files read', () => {
    // With a viewed version the tab makes two runtime reads: every version, and
    // the files of the viewed version (groupBy 'file'). Each gets its own answer.
    const answerReads = ({ files = success({ rows: [] }), versions = success(RUNTIME) } = {}) => {
      hooks.runtime.mockImplementation((_skillId, options) => (options?.groupBy === 'file' ? files : versions));
    };
    const fileReads = () => hooks.runtime.mock.calls.filter(([, options]) => options?.groupBy === 'file');
    const showViewed = (props = {}) => renderRuntime(<RuntimeTab skill={SKILL} productionVersion={3} viewingVersion={4} viewingVersionId={V4} {...props} />);
    const filesSection = () => document.querySelector('[data-section="files-read"]');

    beforeEach(() => { hooks.runtime.mockClear(); });

    it('shows the files read of the viewed version under Loaded by', () => {
      answerReads({
        files: success({
          rows: [{ versionId: V4, version: 4, traces: 9, loads: 11, file: { ordinal: 1, path: 'references/api.md' }, links: {} }],
          summary: { filesRead: { loadsWithEvidence: 11, unmanagedReads: 2, droppedReads: 0, unmatchedEntries: 0, malformedLoads: 0 } },
        }),
      });
      showViewed();
      expect(fileReads().at(-1)).toEqual([SKILL.id, expect.objectContaining({ versionIds: [V4], window: '7d', projectIds: [] })]);
      const files = screen.getByRole('table', { name: 'Files read' });
      expect(within(files).getByText('references/api.md')).toBeInTheDocument();
      expect(before(screen.getByRole('table', { name: 'Loaded by' }), files)).toBe(true);
      expect(before(files, screen.getByRole('button', { name: 'About this data' }))).toBe(true);
      // Production is v3 here, so the lead must name the version in view.
      expect(screen.getByText('Files of v4 read by agents, by published file name.')).toBeInTheDocument();
      expect(screen.getByText('2 reads of unmanaged files (outside the published version)')).toBeInTheDocument();
    });

    it('keeps Loaded by when only the files read fails, and offers a retry for it', () => {
      answerReads({ files: failure('runtime_read_unavailable') });
      showViewed();
      expect(screen.getByRole('table', { name: 'Loaded by' })).toBeInTheDocument();
      expect(screen.queryByRole('table', { name: 'Files read' })).toBeNull();
      const files = within(filesSection());
      expect(files.getByRole('heading', { name: 'Files read' })).toBeInTheDocument();
      expect(files.getByRole('alert')).toHaveTextContent("Couldn't load the files read.");
      expect(files.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    });

    it("still lists the viewed version's files when the read of every version is too large", () => {
      answerReads({
        files: success({ rows: [{ versionId: V4, version: 4, file: { ordinal: 0, path: 'SKILL.md' }, loads: 3, traces: 2, links: {} }] }),
        versions: failure('runtime_read_too_large'),
      });
      showViewed();
      expect(fileReads()).not.toHaveLength(0);
      const files = screen.getByRole('table', { name: 'Files read' });
      expect(within(files).getAllByRole('row')).toHaveLength(2);
      expect(within(files).getByText('SKILL.md')).toBeInTheDocument();
      const allVersions = screen.getByText('Could not load runtime data. Your skill and versions are unchanged.');
      expect(before(allVersions, files)).toBe(true);
    });

    it('makes no file read once the projects turn out to be unreadable', () => {
      answerReads({ versions: failure('project_not_readable', 403) });
      showViewed();
      expect(fileReads()).toHaveLength(0);
      expect(filesSection()).toBeNull();
    });

    it('leaves Files read out when the workspace has no tracing project', () => {
      answerReads({ versions: success({ ...RUNTIME, rows: [], failedLoads: null, mismatch: null, diagnosis: { state: 'no_tracing_project' } }) });
      showViewed();
      expect(fileReads()).toHaveLength(0);
      expect(filesSection()).toBeNull();
    });

    it('shows counts of unnamed reads when no load of a published file was recorded', () => {
      answerReads({
        files: success({ rows: [], summary: { filesRead: { unmanagedReads: 5 } } }),
        versions: success({ ...RUNTIME, rows: [], diagnosis: { state: 'awaiting_loads' } }),
      });
      showViewed();
      expect(screen.getByText('5 reads of unmanaged files (outside the published version)')).toBeInTheDocument();
      expect(screen.queryByRole('table', { name: 'Loaded by' })).toBeNull();
    });

    it('reads the files for the window chosen on the tab', () => {
      answerReads();
      showViewed();
      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Window' }));
      fireEvent.click(screen.getByRole('option', { name: '24 hours' }));
      expect(fileReads().at(-1)[1]).toEqual(expect.objectContaining({ window: '24h', versionIds: [V4] }));
    });

    it('shows no Files read section without a version to read', () => {
      show();
      expect(fileReads()).toHaveLength(0);
      expect(filesSection()).toBeNull();
    });
  });
});

it('pages Runtime rows and restarts on a different window', () => {
  hooks.runtime.mockReturnValue(success({ ...RUNTIME, nextCursor: 'page-two' }));
  show();
  fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
  expect(hooks.runtime.mock.calls.at(-1)[1].cursor).toBe('page-two');
  fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Window' }));
  fireEvent.click(screen.getByRole('option', { name: '24 hours' }));
  expect(hooks.runtime.mock.calls.at(-1)[1].cursor).toBeUndefined();
  expect(screen.getByText('Page 1')).toBeInTheDocument();
});

it('keeps the pager while a later page loads or fails, so page 1 stays reachable', () => {
  const firstPage = success({ ...RUNTIME, nextCursor: 'page-two' });
  let laterPage = pending();
  hooks.runtime.mockImplementation((_skillId, options) => (options.cursor ? laterPage : firstPage));
  const rendered = show();
  const pagerButton = (name) => screen.queryByRole('button', { name });
  fireEvent.click(pagerButton('Next page'));
  expect(screen.getByRole('progressbar', { name: 'Loading runtime data' })).toBeInTheDocument();
  expect(screen.getByText('Page 2')).toBeInTheDocument();
  expect(pagerButton('Previous page')).toBeDisabled();

  laterPage = failure('runtime_read_unavailable');
  rendered.update(tab());
  expect(screen.getAllByRole('button', { name: /Retry/ })).toHaveLength(1);
  expect(pagerButton('Next page')).toBeDisabled();
  fireEvent.click(pagerButton('Previous page'));
  expect(lastRead()[1].cursor).toBeUndefined();
  expect(screen.getByRole('table', { name: 'Loaded by' })).toBeInTheDocument();

  // A denied later page takes the pager away with the rows.
  laterPage = failure('project_not_readable', 403);
  fireEvent.click(pagerButton('Next page'));
  expect(pagerButton('Previous page')).not.toBeInTheDocument();
});
