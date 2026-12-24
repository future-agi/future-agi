import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import axios from 'src/utils/axios';
import RuntimeTabHarness from './__tests__/RuntimeTabHarness';
import HeaderMoveChip from './MoveStateChip';
import { setSkillTracesOverride } from './skillTracesFlag';
import { MOVE, NOW, RUNTIME, SKILL, renderRuntime } from './__tests__/fixtures';

// The skill page as a person opens it: the header chip and the Runtime tab
// under one real query client, with the real read hooks. Only the network is
// replaced, and every request waits until the test answers it.
vi.mock('src/utils/axios', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('src/auth/hooks', () => ({ useAuthContext: () => ({ authenticated: true, user: { id: 'user-a' } }) }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => ({ currentOrganizationId: 'org-a', isReady: true }) }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => ({ currentWorkspaceId: 'ws-a', isReady: true }) }));
vi.mock('src/sections/skills/governance/AdoptionPanel', () => ({ AuthorizedProjectPicker: () => null }));
vi.mock('src/components/iconify', () => ({ default: () => null }));
vi.mock('notistack', async (load) => ({ ...(await load()), enqueueSnackbar: vi.fn() }));

const NEWER = { ...MOVE, eventId: 'event-2', fromVersion: 4, toVersion: 5 };
const MOVED = 'Production moved from v3 to v4 · 24 hours each side';
const MOVED_AGAIN = 'Production moved from v4 to v5 · 24 hours each side';

let client;
let requests;
const newest = (matches) => requests.filter(matches).at(-1);
const isComparison = ({ url }) => url.endsWith('/comparison/');
const headerRead = () => newest((request) => isComparison(request) && !request.params.event_id);
const cardRead = () => newest((request) => isComparison(request) && request.params.event_id);
const tabRead = () => newest(({ url, params }) => url.endsWith('/usage/') && !params.projection);
// React Query hands results on in a later timer, so each step is followed by
// two turns: one for its result, one for the reads that its render starts.
const step = (run) => act(async () => {
  run();
  for (let turn = 0; turn < 2; turn += 1) await new Promise((done) => { setTimeout(done, 0); });
});
const answer = (request, result) => step(() => request.resolve({ data: { result } }));
const fail = (request) => step(() => request.reject({ statusCode: 503, code: 'runtime_read_unavailable' }));
const tabWith = (move) => ({ ...RUNTIME, move: { eventId: move.eventId, label: 'production' } });
const loadingMove = () => screen.queryByLabelText('Loading this move');

async function openPage(route) {
  renderRuntime(
    <QueryClientProvider client={client}>
      <HeaderMoveChip skillId={SKILL.id} />
      <RuntimeTabHarness productionVersion={4} viewingVersion={4} />
    </QueryClientProvider>,
    { route },
  );
  await waitFor(() => expect(tabRead()).toBeDefined());
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  setSkillTracesOverride(true);
  requests = [];
  axios.get.mockImplementation((url, { params = {} } = {}) => new Promise((resolve, reject) => { requests.push({ url, params, resolve, reject }); }));
  // The app's own freshness (app.jsx): an answer is reused for 5 seconds.
  client = new QueryClient({ defaultOptions: { queries: { staleTime: 5000 } } });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.useRealTimers();
  setSkillTracesOverride(null);
});

describe('the production move card beside the header, which has asked for the latest move', () => {
  it('shows together with the tab, before its own read has an answer', async () => {
    await openPage();
    await answer(headerRead(), MOVE);
    await answer(tabRead(), tabWith(MOVE));
    expect(screen.getByText(MOVED)).toBeVisible();
    expect(loadingMove()).toBeNull();
    // Its own answer then takes over.
    await answer(cardRead(), { ...MOVE, verdict: 'no_change', complete: true, soFar: false, fromVersion: 2 });
    expect(screen.getByText('Production moved from v2 to v4 · 24 hours each side')).toBeVisible();
  });

  it('shows as soon as the header has its answer when the tab was ready first', async () => {
    await openPage();
    await answer(tabRead(), tabWith(MOVE));
    expect(loadingMove()).toBeInTheDocument();
    await answer(headerRead(), MOVE);
    expect(screen.getByText(MOVED)).toBeVisible();
  });

  it('shows at once for a link to this move', async () => {
    await openPage('/dashboard/skills/skill-a?tab=runtime&move=event-1&window=24h');
    await answer(headerRead(), MOVE);
    await answer(tabRead(), tabWith(MOVE));
    expect(screen.getByText(MOVED)).toBeVisible();
  });

  it('waits for its own read when the header has another move or another window', async () => {
    await openPage();
    await answer(headerRead(), MOVE);
    await answer(tabRead(), tabWith(NEWER));
    expect(screen.queryByText(MOVED)).toBeNull();
    expect(loadingMove()).toBeInTheDocument();
    await answer(cardRead(), NEWER);
    expect(screen.getByText(MOVED_AGAIN)).toBeVisible();
    cleanup();
    client.clear();

    await openPage('/dashboard/skills/skill-a?tab=runtime&move=event-1&window=6h');
    await answer(headerRead(), MOVE);
    await answer(tabRead(), tabWith(MOVE));
    expect(cardRead().params).toMatchObject({ event_id: 'event-1', window: '6h' });
    expect(screen.queryByText(MOVED)).toBeNull();
    expect(loadingMove()).toBeInTheDocument();
  });

  it('does not use an answer of the header once a later read of it failed', async () => {
    await openPage();
    await answer(headerRead(), MOVE);
    await step(() => { client.refetchQueries({ predicate: ({ queryKey }) => queryKey.includes('runtimeComparison') }); });
    await fail(headerRead());
    await answer(tabRead(), tabWith(MOVE));
    expect(screen.queryByText(MOVED)).toBeNull();
    expect(loadingMove()).toBeInTheDocument();
  });

  it('never goes blank while production moves again', async () => {
    await openPage();
    await answer(headerRead(), MOVE);
    await answer(tabRead(), tabWith(MOVE));
    await answer(cardRead(), MOVE);
    // As after a rollback on this card: both reads run again, the header's ends first.
    const tabBefore = tabRead();
    await step(() => { client.invalidateQueries(); });
    expect(tabRead()).not.toBe(tabBefore);
    await answer(headerRead(), NEWER);
    expect(screen.getByText(MOVED)).toBeVisible();
    await answer(tabRead(), tabWith(NEWER));
    expect(screen.getByText(MOVED_AGAIN)).toBeVisible();
  });

  it('offers the next page only from its own answer', async () => {
    await openPage();
    await answer(headerRead(), { ...MOVE, nextCursor: 'of-the-header' });
    await answer(tabRead(), tabWith(MOVE));
    expect(screen.getByText(MOVED)).toBeVisible();
    // The server ties a cursor to its question, and the header's had no id.
    expect(screen.queryByRole('button', { name: 'Next page' })).toBeNull();
    await answer(cardRead(), { ...MOVE, nextCursor: 'of-the-card' });
    await step(() => screen.getByRole('button', { name: 'Next page' }).click());
    expect(cardRead().params).toMatchObject({ event_id: 'event-1', cursor: 'of-the-card' });
    expect(loadingMove()).toBeInTheDocument();
  });

  it.each(['24h', '6h'])('only looks at the answer of the header, with a window of %s', async (window) => {
    await openPage(`/dashboard/skills/skill-a?tab=runtime&move=event-1&window=${window}`);
    await answer(headerRead(), MOVE);
    await answer(tabRead(), tabWith(MOVE));
    expect(requests.filter(isComparison).map(({ params }) => [params.event_id, params.window])).toEqual([[undefined, '24h'], ['event-1', window]]);
  });
});
