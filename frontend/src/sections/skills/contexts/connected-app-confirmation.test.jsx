import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import ContextDetailController from './ContextDetailController';

// The Connected apps panel as the controller builds it, with the real list and the real "Connect an app" button.
// Only the reads and the other panels are stand-ins.
const state = vi.hoisted(() => ({ apps: null, connect: vi.fn() }));
const query = (data) => ({ data, isLoading: false, isError: false, isFetching: false, refetch: vi.fn() });
const list = (...results) => ({ results, count: results.length, page: 1, pageSize: 25, asOf: '2026-12-24T05:00:00Z' });
const app = (id, name) => ({
  binding: { id, contextId: 'ctx-1', name, kind: 'runtime', selector: { label: 'production' } },
  desired: null, loaded: null, observationAgeSeconds: null, states: ['unknown'], observationsComplete: true, nextActionCode: 'observe_runtime',
});

vi.mock('src/api/skills/testing', () => ({ useSkillV11Scope: () => ({ identity: 'org/ws/user', scope: { organizationId: 'org', workspaceId: 'ws' } }) }));
vi.mock('src/api/skills/context-authoring', () => ({
  useContextDetail: () => query({ context: { id: 'ctx-1', name: 'support-agent', latestVersion: 1, labels: [] }, releaseState: { permissions: { canPublish: true, canIssueCredentials: false } } }),
  useContextDraft: () => query(undefined),
}));
vi.mock('src/api/skills/context-consumers', () => ({
  useContextBindings: () => query({ results: [] }),
  useCreateContextBinding: () => ({ mutateAsync: state.connect, isPending: false }),
}));
vi.mock('src/api/skills/context-production', () => ({
  contextReviewReady: () => false,
  useContextVersions: () => query({ results: [] }),
  useContextInspection: () => query(undefined),
  useContextInspectionFile: () => query(undefined),
  useContextConsumers: () => query(state.apps),
}));
vi.mock('../utils/origin', () => ({ publicApiOrigin: () => ({ origin: 'https://api.example.test', error: null }) }));
vi.mock('../utils/access', () => ({ useSkillsAccess: () => ({ ready: true, isViewer: false, canWrite: true }) }));
vi.mock('./ContextDetailView', () => ({ default: (props) => props.sections.consumers }));
vi.mock('./ContextVersionsTable', () => ({ default: () => null }));
vi.mock('./ContextUsePanel', () => ({ default: () => null }));
vi.mock('./ContextPilotCredentials', () => ({ default: () => null }));
vi.mock('./ContextMigrationExport', () => ({ default: () => null }));
vi.mock('./ContextTestsPanel', () => ({ default: () => null }));
vi.mock('./J6RecoveryPanel', () => ({ default: () => null }));

const page = () => (
  <MemoryRouter initialEntries={['/dashboard/skills/contexts/ctx-1?tab=consumers']}>
    <Routes><Route path="/dashboard/skills/contexts/:contextId" element={<ContextDetailController />} /></Routes>
  </MemoryRouter>
);
const dialogClosed = () => waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
// Connects one app; the list the server sends afterwards is given to the page as its next answer.
const connect = async (view, name, ...apps) => {
  state.connect.mockResolvedValueOnce({ id: name, name, revision: 1 });
  fireEvent.click(screen.getByRole('button', { name: 'Connect an app' }));
  fireEvent.change(screen.getByLabelText('App name'), { target: { value: name } });
  const file = new File([JSON.stringify({ entrypoint: 'app:invoke' })], 'app.json', { type: 'application/json' });
  fireEvent.change(screen.getByLabelText('Config file'), { target: { files: [file] } });
  await screen.findByText('app:invoke');
  fireEvent.click(screen.getByRole('button', { name: 'Connect app' }));
  await screen.findByText(`Registered ${name} · configuration r1`);
  state.apps = list(...apps);
  view.rerender(page());
  await dialogClosed();
};
const confirmations = () => screen.queryAllByText(/^Registered /).map((line) => line.textContent);

beforeEach(() => { state.apps = list(); state.connect.mockReset(); });
afterEach(cleanup);

it('keeps the confirmation when the first connected app replaces the empty state', async () => {
  const view = render(page());
  expect(screen.getByText('No apps connected yet')).toBeVisible();
  await connect(view, 'Refund agent', app('first', 'Refund agent'));
  expect(screen.getByRole('table', { name: 'Context delivery observations' })).toBeInTheDocument();
  expect(confirmations()).toEqual(['Registered Refund agent · configuration r1']);
});

it('clears the confirmation when the next app is being connected, and then shows only that one', async () => {
  const view = render(page());
  await connect(view, 'Refund agent', app('first', 'Refund agent'));
  fireEvent.click(screen.getByRole('button', { name: 'Connect an app' }));
  expect(confirmations()).toEqual([]);
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  await dialogClosed();
  expect(confirmations()).toEqual([]);
  await connect(view, 'Order agent', app('first', 'Refund agent'), app('second', 'Order agent'));
  expect(confirmations()).toEqual(['Registered Order agent · configuration r1']);
});
