import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import axios from 'src/utils/axios';
import RuntimeTabHarness from './__tests__/RuntimeTabHarness';
import HeaderMoveChip from './MoveStateChip';
import { MOVE_CARD_ERROR } from './runtimeCopy';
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
const comparisons = () => requests.filter((request) => request.url.endsWith('/comparison/'));
const tabRead = () => requests.find((request) => request.url.endsWith('/usage/') && !request.params.projection);
// React Query hands results on in a later timer, so each reply is followed by
// two turns: one for the reply, one for the reads that its render starts.
const reply = (send) => act(async () => {
  send();
  for (let turn = 0; turn < 2; turn += 1) await new Promise((done) => { setTimeout(done, 0); });
});
const answer = (request, result) => reply(() => request.resolve({ data: { result } }));
const fail = (request) => reply(() => request.reject({ statusCode: 503, code: 'runtime_read_unavailable' }));
const tabReadWith = (move) => ({ ...RUNTIME, move: { eventId: move.eventId, label: 'production' } });
const chip = () => screen.queryByRole('link', { name: /crossed the threshold/ });
const loadingMove = () => screen.queryByLabelText('Loading this move');

async function openPage() {
  renderRuntime(
    <QueryClientProvider client={client}>
      <HeaderMoveChip skillId={SKILL.id} />
      <RuntimeTabHarness productionVersion={4} viewingVersion={4} />
    </QueryClientProvider>,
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

describe('the latest production move on the skill page', () => {
  it('is asked for once, with the page, and shows together with the tab', async () => {
    await openPage();
    expect(comparisons()).toHaveLength(1);
    expect(comparisons()[0].params).not.toHaveProperty('event_id');
    await answer(comparisons()[0], MOVE);
    expect(chip()).toBeVisible();
    await answer(tabRead(), tabReadWith(MOVE));
    expect(screen.getByText(MOVED)).toBeVisible();
    expect(comparisons()).toHaveLength(1);
  });

  it('needs no second request when the tab is ready before the answer', async () => {
    await openPage();
    await answer(tabRead(), tabReadWith(MOVE));
    expect(loadingMove()).toBeInTheDocument();
    expect(comparisons()).toHaveLength(1);
    await answer(comparisons()[0], MOVE);
    expect(screen.getByText(MOVED)).toBeVisible();
  });

  it('stays in view while an answer older than 5 seconds is refreshed', async () => {
    await openPage();
    await answer(comparisons()[0], MOVE);
    vi.setSystemTime(NOW + 10_000);
    await answer(tabRead(), tabReadWith(MOVE));
    expect(comparisons()).toHaveLength(2);
    expect(screen.getByText(MOVED)).toBeVisible();
    expect(loadingMove()).toBeNull();
  });

  it('is the one the tab names, never an earlier one the header still holds', async () => {
    await openPage();
    await answer(comparisons()[0], MOVE);
    await answer(tabRead(), tabReadWith(NEWER));
    expect(screen.queryByText(MOVED)).toBeNull();
    expect(loadingMove()).toBeInTheDocument();
    expect(comparisons().at(-1).params).toMatchObject({ event_id: 'event-2' });
    await answer(comparisons().at(-1), NEWER);
    expect(screen.getByText(MOVED_AGAIN)).toBeVisible();
  });

  it('is asked for again by the card when the first request failed', async () => {
    await openPage();
    await fail(comparisons()[0]);
    await answer(tabRead(), tabReadWith(MOVE));
    expect(screen.queryByText(MOVE_CARD_ERROR)).toBeNull();
    expect(comparisons()).toHaveLength(2);
    await answer(comparisons()[1], MOVE);
    expect(screen.getByText(MOVED)).toBeVisible();
    expect(chip()).toBeVisible();
  });

  it('pages with the question of its first page', async () => {
    await openPage();
    await answer(comparisons()[0], { ...MOVE, nextCursor: 'page-two' });
    await answer(tabRead(), tabReadWith(MOVE));
    fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
    await waitFor(() => expect(comparisons()).toHaveLength(2));
    const { cursor, ...question } = comparisons()[1].params;
    expect(cursor).toBe('page-two');
    expect(question).toEqual(comparisons()[0].params);
  });
});
