import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, within } from '@testing-library/react';
import ContextReleaseCard from './ContextReleaseCard';
import ProductionMoveCard, { MoveSeries } from './ProductionMoveCard';
import { forbiddenRuntimeWords } from './runtimeCopy';
import { setSkillTracesOverride } from './skillTracesFlag';
import { ATTRIBUTION, MOVE, NOW, SKILL, V4, links, failure, pending, renderRuntime, success } from './__tests__/fixtures';

const hooks = vi.hoisted(() => ({ comparison: vi.fn(), contextComparison: vi.fn(), series: vi.fn(), available: vi.fn(), dialog: vi.fn() }));
vi.mock('src/api/skills/runtime', async (importOriginal) => ({
  ...(await importOriginal()),
  useSkillComparison: hooks.comparison,
  useContextComparison: hooks.contextComparison,
  useSkillRuntimeSeries: hooks.series,
}));
vi.mock('src/api/skills/endpoints', async (importOriginal) => ({
  ...(await importOriginal()),
  labelRollbackAvailable: hooks.available,
}));
vi.mock('./RollbackDialog', async () => {
  const { createElement } = await import('react');
  return {
    default: (props) => {
      hooks.dialog(props);
      return props.open ? createElement('div', { role: 'dialog', 'aria-label': 'Roll back this move' }, props.move.eventId) : null;
    },
  };
});
vi.mock('src/components/iconify', () => ({ default: () => null }));
vi.mock('notistack', async (load) => ({ ...(await load()), enqueueSnackbar: vi.fn() }));

const show = (data, props = {}) => {
  hooks.comparison.mockReturnValue(data && data.isPending !== undefined ? data : success(data));
  return renderRuntime(<ProductionMoveCard skillId={SKILL.id} eventId="event-1" {...props} />);
};
const sectionOrder = () => [...document.querySelectorAll('[data-section]')].map((node) => node.dataset.section);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  setSkillTracesOverride(true);
  hooks.series.mockReturnValue(success({ series: [] }));
  // Until the generated contract lists the rollback route, the card keeps the Versions-tab flow.
  hooks.available.mockReturnValue(false);
  hooks.dialog.mockClear();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  setSkillTracesOverride(null);
});

describe('ProductionMoveCard', () => {
  it('asks for the event and window named in the URL', () => {
    show(MOVE, { window: '6h' });
    expect(hooks.comparison).toHaveBeenCalledWith(SKILL.id, { eventId: 'event-1', window: '6h', projectIds: [], cursor: undefined });
    expect(screen.getByText('Production moved from v3 to v4 · 24 hours each side')).toBeInTheDocument();
  });

  it('while collecting, shows counts and no change or arrows', () => {
    show({ ...MOVE, verdict: 'watching', soFar: false, primaryAction: null, collecting: { hoursElapsed: 6, hoursTotal: 24, tracesSoFar: 212 } });
    expect(screen.getByText('Collecting: 6 of 24 hours, 212 traces so far')).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/[↑↓]/);
    expect(screen.queryByRole('link', { name: /Review/ })).not.toBeInTheDocument();
  });

  it('once the sample rule is met on an open window, marks changes as so far', () => {
    show(MOVE);
    expect(screen.getAllByText('so far · 6 of 24 h').length).toBeGreaterThan(0);
    expect(screen.getAllByText(/↑ 1\.3 pts · so far · 6 of 24 h/).length).toBeGreaterThan(0);
    expect(screen.getByText('Worse so far after the move')).toBeInTheDocument();
  });

  it('after the window closes, shows the final verdict without "so far"', () => {
    show({ ...MOVE, complete: true, soFar: false, verdict: 'worse' });
    expect(screen.getByText('Worse after the move')).toBeInTheDocument();
    expect(screen.queryByText(/so far/)).not.toBeInTheDocument();
  });

  it('orders same agents, then the control, then all agents, with the triggering metric first', () => {
    show(MOVE);
    expect(sectionOrder().slice(0, 4)).toEqual(['same-agents', 'control', 'all-agents', 'by-agent']);
    const same = document.querySelector('[data-section="same-agents"]');
    expect([...same.querySelectorAll('[data-metric]')].map((row) => row.dataset.metric)).toEqual(['failed_requests', 'latency_p95']);
    expect(screen.getAllByText('v3 in the same period, 2 agents').length).toBeGreaterThan(0);
    expect(screen.getAllByText('All agents').length).toBeGreaterThan(0);
  });

  it('says why each agent has or has not moved, in the six wordings', () => {
    show(MOVE);
    [
      'Got v4',
      'Still on v3: the app asks for v3',
      'Still on v3: pinned in support-agent',
      'Still on v3: waiting for a support-agent release',
      'Loaded multiple versions, including v4',
      'Not seen after this move',
    ].forEach((text) => expect(screen.getByText(text)).toBeInTheDocument());
    expect(screen.getAllByRole('link', { name: 'Open context' })).toHaveLength(2);
  });

  it('offers one primary action, Review failed requests, only when worse', () => {
    const onRollback = vi.fn();
    const view = show(MOVE, { onRollback });
    const review = screen.getByRole('link', { name: 'Review 31 failed requests' });
    expect(review.getAttribute('href')).toMatch(/^\/dashboard\/observe\/p1\/llm-tracing\?/);
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    expect(onRollback).toHaveBeenCalledWith(3);
    view.unmount();
    show({ ...MOVE, complete: true, soFar: false, verdict: 'no_change', primaryAction: null });
    expect(screen.queryByRole('link', { name: /Review/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Roll back/ })).not.toBeInTheDocument();
  });

  it('opens a previewed rollback of this move when the server serves the route', () => {
    hooks.available.mockReturnValue(true);
    const onRollback = vi.fn();
    show(MOVE, { onRollback });
    expect(screen.queryByRole('dialog', { name: 'Roll back this move' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    expect(screen.getByRole('dialog', { name: 'Roll back this move' })).toHaveTextContent('event-1');
    expect(onRollback).not.toHaveBeenCalled();
    expect(hooks.dialog).toHaveBeenLastCalledWith(expect.objectContaining({
      open: true,
      skillId: SKILL.id,
      move: expect.objectContaining({ eventId: 'event-1', label: 'production', fromVersion: 3, toVersion: 4 }),
    }));
  });

  it('keeps an open rollback on the move it opened for when a refetch brings a newer move', () => {
    hooks.available.mockReturnValue(true);
    const view = show(MOVE);
    fireEvent.click(screen.getByRole('button', { name: 'Roll back to v3' }));
    hooks.comparison.mockReturnValue(success({ ...MOVE, eventId: 'event-9', fromVersion: 4, toVersion: 5 }));
    view.update(<ProductionMoveCard skillId={SKILL.id} eventId="event-1" />);
    expect(screen.getByRole('dialog', { name: 'Roll back this move' })).toHaveTextContent('event-1');
    expect(hooks.dialog).toHaveBeenLastCalledWith(expect.objectContaining({
      move: expect.objectContaining({ eventId: 'event-1', fromVersion: 3, toVersion: 4 }),
    }));
  });

  it('shows the recorded consequence and offers the rollback after a recorded regression', () => {
    const view = show({ ...MOVE, complete: true, soFar: false, verdict: 'no_change', primaryAction: null, consequence: { outcome: 'regressed', windowComplete: false } });
    expect(screen.getByText('Recorded: worse after the move, before its window closed')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Roll back to v3' })).toBeInTheDocument();
    view.unmount();
    show({ ...MOVE, complete: true, soFar: false, verdict: 'no_change', primaryAction: null, consequence: { outcome: 'held', windowComplete: true } });
    expect(screen.getByText('Recorded: held after the move')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /Roll back/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Roll back/ })).toBeNull();
  });

  describe('a live read of only some projects', () => {
    const closed = { ...MOVE, complete: true, soFar: false, primaryAction: null, truncated: true };

    it('scopes a no-change verdict to the projects read, beside a recorded workspace regression', () => {
      // The regression is confined to a project past the live read's first 50:
      // the recorded outcome read every project, the live view did not.
      show({ ...closed, verdict: 'no_change', consequence: { outcome: 'regressed', windowComplete: true } });
      expect(screen.getByText('No change after the move in the projects read')).toBeInTheDocument();
      expect(screen.queryByText('No change after the move')).toBeNull();
      expect(document.querySelector('[data-line="partial-scope"]')).toHaveTextContent("This live view read only some of this workspace's projects.");
      expect(screen.getByText('Recorded: worse after the move')).toBeInTheDocument();
      expect(screen.getByRole('link', { name: 'Roll back to v3' })).toBeInTheDocument();
    });

    it('marks a recorded held outcome as covering every project', () => {
      show({ ...closed, verdict: 'no_change', consequence: { outcome: 'held', windowComplete: true } });
      expect(screen.getByText('Recorded: held after the move (all projects)')).toBeInTheDocument();
    });

    it('leaves a worse verdict unqualified: a regression among the projects read is real', () => {
      show({ ...MOVE, truncated: true });
      expect(screen.getByText('Worse so far after the move')).toBeInTheDocument();
      expect(document.querySelector('[data-line="partial-scope"]')).toBeNull();
    });

    it('says nothing extra when every project was read', () => {
      show({ ...closed, truncated: false, verdict: 'no_change' });
      expect(screen.getByText('No change after the move')).toBeInTheDocument();
      expect(document.querySelector('[data-line="partial-scope"]')).toBeNull();
    });
  });

  it('does not invent zero before-and-after measurements for a first release', () => {
    show({ ...MOVE, fromVersion: null, sameAgents: { ...MOVE.sameAgents, agents: 0 } });
    expect(screen.getByText(/There is no same-agent comparison yet/)).toBeVisible();
    expect(screen.queryByRole('table', { name: 'Same agents before and after' })).toBeNull();
  });

  it('says the same-agent rows count only loads of the moved-to version', () => {
    const view = show(MOVE);
    expect(screen.getByText('5 agents that loaded v4 after the move and were active before. After counts only v4 loads.')).toBeVisible();
    view.unmount();
    show({ ...MOVE, sameAgents: { ...MOVE.sameAgents, agents: 0 } });
    expect(screen.getByText('No agent active before the move has loaded v4 yet. There is no same-agent comparison yet.')).toBeVisible();
  });

  describe('not enough data', () => {
    const counts = (before, after) => ({ metrics: [{ metric: 'failed_requests', before: null, after: null, delta: null, lowSample: true, beforeTraces: before, afterTraces: after }] });
    const closed = (overrides) => ({ ...MOVE, complete: true, soFar: false, verdict: 'not_enough_data', trigger: null, primaryAction: null, ...overrides });
    const noSameAgents = { sameAgents: { ...MOVE.sameAgents, agents: 0 } };
    it.each([
      ['a first release', { fromVersion: null, fromVersionId: null, ...noSameAgents, allAgents: counts(0, 5000) }, 'There was no version before v4 to compare with', false],
      ['a removal', { toVersion: null, toVersionId: null, ...noSameAgents, allAgents: counts(300, 0) }, 'This move has no new version to judge', false],
      ['a short before side', { allAgents: counts(10, 500) }, 'v3 was loaded too few times before the move to compare', false],
      ['a short moved-to side', { allAgents: counts(300, 12) }, 'v4 was loaded too few times after the move to judge it', true],
    ])('badges %s by its cause', (_name, overrides, text, namesMovedTo) => {
      show(closed(overrides));
      expect(screen.getByText(text)).toBeInTheDocument();
      expect(screen.queryAllByText(/loaded too few times after the move/)).toHaveLength(namesMovedTo ? 1 : 0);
    });

    it('says a removal has no same-agent comparison instead of waiting for a new version', () => {
      show(closed({ toVersion: null, toVersionId: null, ...noSameAgents, allAgents: counts(300, 0) }));
      expect(screen.getByText('This move has no new version, so there is no same-agent comparison.')).toBeVisible();
      expect(screen.queryByText(/has loaded the new version/)).toBeNull();
    });
  });

  it('shows only measured after-window values for the old-version control', () => {
    show(MOVE);
    const control = within(screen.getByRole('table', { name: 'v3 in the same period, 2 agents' }));
    expect(control.getByRole('columnheader', { name: 'After' })).toBeVisible();
    expect(control.queryByRole('columnheader', { name: 'Before' })).toBeNull();
    expect(control.queryByRole('columnheader', { name: 'Change' })).toBeNull();
  });

  it.each([['latency_p95', 'Review slowest requests'], ['eval:eval-1', 'Review failed evaluations']])('opens the after-window evidence for %s, even with no failed requests', (metric, name) => {
    const cohort = links('p2', V4);
    const target = metric === 'latency_p95' ? cohort.slowest : cohort.eval_failed['eval-1'];
    show({ ...MOVE, trigger: { metric }, allAgents: { metrics: [{ metric: 'failed_requests', afterCount: 0 }] }, sameAgents: { ...MOVE.sameAgents, links: { after: { [metric]: target } } } });
    expect(screen.queryByRole('link', { name: 'Review 0 failed requests' })).toBeNull();
    const url = new URL(screen.getByRole('link', { name }).getAttribute('href'), 'http://localhost');
    expect(url.pathname).toContain('/observe/p2/');
    if (metric === 'latency_p95') expect(JSON.parse(url.searchParams.get('observeLinkSort'))).toEqual({ column_id: 'latency', direction: 'desc' });
    else expect(JSON.parse(url.searchParams.get('observeLinkFilter'))).toContainEqual(expect.objectContaining({ column_id: 'eval.eval-1' }));
  });

  it('offers the exact project-specific trace sets for a multi-project latency regression', () => {
    const projects = ['one', 'two'].map((projectId, index) => ({ projectId, projectName: `Workspace ${projectId}`, traces: 40 + index,
      link: { ...links(projectId, V4).slowest, filters: [{ column_id: 'skill.trace_cohort', filter_config: { col_type: 'SKILL', filter_type: 'text', filter_op: 'equals', filter_value: String(index + 1).repeat(64) } }] } }));
    show({ ...MOVE, trigger: { metric: 'latency_p95' }, sameAgents: { ...MOVE.sameAgents, links: { after: { latency_p95: { project_id: null, projects } } } } });
    fireEvent.click(screen.getByRole('button', { name: 'Review slowest requests' }));
    expect(screen.getByRole('menuitem', { name: 'Workspace one · 40 traces' })).toBeVisible();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Workspace two · 41 traces' }));
    const target = new URL(screen.getByTestId('location').textContent, 'http://localhost');
    expect(target.pathname).toContain('/observe/two/');
    expect(JSON.parse(target.searchParams.get('observeLinkFilter'))).toEqual(projects[1].link.filters);
    expect(JSON.parse(target.searchParams.get('observeLinkSort'))).toEqual({ column_id: 'latency', direction: 'desc' });
  });

  it('notes a before-window cut by an earlier move', () => {
    show({ ...MOVE, beforeCutAt: '2026-11-14T10:00:00Z' });
    expect(screen.getByText(/The before period starts at the earlier move to v3 on/)).toBeInTheDocument();
  });

  it('shows a skeleton while loading and an inline error with Retry', () => {
    const view = show(pending());
    expect(screen.getByRole('progressbar', { name: 'Loading this move' })).toBeInTheDocument();
    view.unmount();
    show(failure('runtime_read_unavailable'));
    expect(screen.getByRole('alert')).toHaveTextContent("Couldn't load this move.");
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });
});

describe('other skills in these traces', () => {
  const section = () => document.querySelector('[data-section="attribution"]');
  const withAttribution = (attribution, extra = {}) => ({ ...MOVE, ...extra, attribution });
  const onlyThisSkill = (overrides) => ({ ...ATTRIBUTION, onlyThisSkill: { ...ATTRIBUTION.onlyThisSkill, ...overrides } });

  it('shows one line of counts per side, after who moved', () => {
    show(withAttribution(ATTRIBUTION));
    expect(within(section()).getByText('Other skills in these traces')).toBeVisible();
    expect(section().querySelector('[data-line="attribution-counts"]'))
      .toHaveTextContent(/^Also loaded another skill: 60 of 300 traces before, 50 of 212 traces after$/);
    expect(section().querySelector('[data-line="attribution-unrecognized"]')).toBeNull();
    expect(sectionOrder().slice(-3)).toEqual(['adoption', 'attribution', 'only-this-skill']);
  });

  it('lists changed co-loaded skills first, each linking to its Runtime tab', () => {
    show(withAttribution(ATTRIBUTION));
    const list = within(section()).getByRole('list', { name: 'Skills also loaded in these traces' });
    const items = within(list).getAllByRole('listitem');
    expect(items.map((item) => item.dataset.changed)).toEqual(['true', 'false']);
    expect(items[0]).toHaveTextContent('v1 before, v2 after · 40 traces before, 32 traces after');
    expect(within(items[0]).getByText('Version changed')).toBeVisible();
    expect(within(items[0]).getByRole('link', { name: 'tone' })).toHaveAttribute('href', '/dashboard/skills/skill-b?tab=runtime');
    expect(items[1]).toHaveTextContent('v2 before, v2 after · 20 traces before, 18 traces after');
    expect(within(items[1]).queryByText('Version changed')).toBeNull();
    expect(within(items[1]).getByRole('link', { name: 'escalation-tone' })).toHaveAttribute('href', '/dashboard/skills/skill-c?tab=runtime');
  });

  it('shows the only-this-skill before and after, with the trigger first and links to its traces', () => {
    show(withAttribution(ATTRIBUTION));
    expect(screen.getByText('Traces from the same agents with no other skill load recorded.')).toBeVisible();
    expect(section().querySelector('[data-line="only-this-skill-agents"]')).toHaveTextContent(/^5 agents have such traces on both sides\.$/);
    const table = screen.getByRole('table', { name: 'Only this skill' });
    expect([...table.querySelectorAll('[data-metric]')].map((row) => row.dataset.metric)).toEqual(['failed_requests', 'traces']);
    const before = within(table).getByRole('link', { name: 'traces before: open traces' });
    expect(before).toHaveTextContent('240');
    expect(before.getAttribute('href')).toMatch(/^\/dashboard\/observe\/p1\/llm-tracing\?/);
    expect(within(table).getByRole('link', { name: 'traces after: open traces' })).toHaveTextContent('180');
    expect(within(table).getByRole('link', { name: 'failed requests after: open traces' }).getAttribute('href')).toMatch(/^\/dashboard\/observe\/p1\/llm-tracing\?/);
    expect(within(table).getByText('↓ 25% · so far · 6 of 24 h')).toBeInTheDocument();
  });

  it('shows no change on a low-sample row, as the other tables do', () => {
    show(withAttribution(onlyThisSkill({ metrics: ATTRIBUTION.onlyThisSkill.metrics.map((row) => ({ ...row, lowSample: true, afterTraces: 12 })) })));
    const table = screen.getByRole('table', { name: 'Only this skill' });
    expect(table.textContent).not.toMatch(/[↑↓]/);
    expect(within(table).getAllByText('—')).toHaveLength(2);
  });

  it('shows no change while the move is still collecting', () => {
    show(withAttribution(ATTRIBUTION, { verdict: 'watching', soFar: false, primaryAction: null, collecting: { hoursElapsed: 6, hoursTotal: 24, tracesSoFar: 212 } }));
    expect(screen.getByRole('table', { name: 'Only this skill' }).textContent).not.toMatch(/[↑↓]/);
  });

  it('says so in words, never "0 agents", and still shows the traces when no agent has single-skill traces on both sides', () => {
    // One-sided traces: the server still pools them into the table and links.
    // An empty side reads as metrics([]) does: count 0, rate null, denominator 0.
    const failed = (row) => row.metric === 'failed_requests';
    const oneSided = ATTRIBUTION.onlyThisSkill.metrics.map((row) => ({ ...row, after: failed(row) ? null : 0, delta: null, lowSample: true, afterTraces: 0, afterCount: failed(row) ? 0 : null, afterDenominator: 0 }));
    show(withAttribution(onlyThisSkill({ agents: 0, metrics: oneSided })));
    expect(screen.getByText('Traces from the same agents with no other skill load recorded.')).toBeVisible();
    expect(section().querySelector('[data-line="only-this-skill-agents"]'))
      .toHaveTextContent(/^No agent has traces with no other skill load on both sides of this move\.$/);
    const table = screen.getByRole('table', { name: 'Only this skill' });
    expect(within(table).getByRole('link', { name: 'traces before: open traces' })).toHaveTextContent('240');
    expect(table.textContent).not.toMatch(/[↑↓]/);
    expect(forbiddenRuntimeWords(section().textContent)).toEqual([]);
  });

  it('shows no table when neither side has a single-skill trace', () => {
    const failed = (row) => row.metric === 'failed_requests';
    const empty = ATTRIBUTION.onlyThisSkill.metrics.map((row) => ({
      ...row, before: failed(row) ? null : 0, after: failed(row) ? null : 0, delta: null, lowSample: true, beforeTraces: 0, afterTraces: 0,
      beforeCount: failed(row) ? 0 : null, afterCount: failed(row) ? 0 : null, beforeDenominator: 0, afterDenominator: 0,
    }));
    show(withAttribution(onlyThisSkill({ agents: 0, metrics: empty })));
    expect(section().querySelector('[data-line="only-this-skill-agents"]')).toHaveTextContent('No agent has traces with no other skill load on both sides of this move.');
    expect(screen.queryByText('Traces from the same agents with no other skill load recorded.')).toBeNull();
    expect(screen.queryByRole('table', { name: 'Only this skill' })).toBeNull();
  });

  it('counts skills it cannot name without naming them', () => {
    show(withAttribution({ ...ATTRIBUTION, unrecognized: { before: 20, after: 0 } }));
    expect(section().querySelector('[data-line="attribution-unrecognized"]'))
      .toHaveTextContent(/^Traces with a skill that can't be named here: 20 before, 0 after$/);
  });

  it('renders nothing when the server sends no attribution', () => {
    const view = show(MOVE);
    expect(section()).toBeNull();
    expect(screen.queryByText('Other skills in these traces')).toBeNull();
    view.unmount();
    show(withAttribution(null));
    expect(section()).toBeNull();
  });

  it('shows one neutral line when the attribution read was unavailable', () => {
    show(withAttribution({ available: false, reason: 'deadline' }));
    expect(section()).toHaveTextContent(/^Other skills in these traces can't be shown for this move right now\.$/);
    expect(section().children).toHaveLength(0);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('table', { name: 'Only this skill' })).toBeNull();
    expect(screen.queryByRole('list', { name: 'Skills also loaded in these traces' })).toBeNull();
    // The rest of the card is unchanged.
    expect(screen.getByText('Worse so far after the move')).toBeInTheDocument();
    expect(sectionOrder().slice(0, 4)).toEqual(['same-agents', 'control', 'all-agents', 'by-agent']);
  });

  it('is not shown on the context release card', () => {
    hooks.contextComparison.mockReturnValue(success({ ...MOVE, attribution: ATTRIBUTION, changedSkills: [{ skillId: 'skill-b', name: 'tone', fromVersion: 1, toVersion: 2, change: 'changed' }] }));
    renderRuntime(<ContextReleaseCard contextId="ctx-1" eventId="event-1" />);
    expect(document.querySelector('[data-section="changed-skills"]')).toBeInTheDocument();
    expect(section()).toBeNull();
    expect(screen.queryByText('Other skills in these traces')).toBeNull();
    expect(screen.queryByRole('table', { name: 'Only this skill' })).toBeNull();
  });
});

it('pages comparison agents while keeping the event and window', () => {
  show({ ...MOVE, nextCursor: 'comparison-two' });
  fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
  expect(hooks.comparison.mock.calls.at(-1)[1]).toMatchObject({ eventId: 'event-1', window: '24h', cursor: 'comparison-two' });
});


describe('version series with sparse observations', () => {
  const time = '2026-11-17T12:00:00Z';
  const line = (version, points) => ({ version, versionId: `version-${version}`, points });
  const point = (value, traces, t = time) => ({ value, t, traces });
  it('shows the actual zero and sample count for one time bucket without drawing a line', () => {
    renderRuntime(<MoveSeries metric="failed_requests" movedAt={time} series={{ series: [line(1, [point(0, 18)]), line(2, [point(null, 0)])] }} />);
    expect(screen.getByText('v1: 0% · one interval · 18 traces')).toBeVisible();
    expect(screen.queryByText(/v2:/)).toBeNull();
    expect(screen.queryByRole('img', { name: 'Failed requests by version' })).toBeNull();
  });
  it('keeps a measured trend beside a version that has only one interval', () => {
    const { container } = renderRuntime(<MoveSeries metric="latency_p95" movedAt={time} series={{ series: [line(1, [point(407, 12)]), line(2, [point(600, 20), point(700, 16, '2026-11-18T12:00:00Z')])] }} />);
    expect(screen.getByText('v1: 407 ms · one interval · 12 traces')).toBeVisible();
    expect(container.querySelectorAll('polyline')).toHaveLength(1);
  });
});
