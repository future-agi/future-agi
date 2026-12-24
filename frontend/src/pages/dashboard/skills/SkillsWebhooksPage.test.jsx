import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { HelmetProvider } from 'react-helmet-async';
import { paths } from 'src/routes/paths';
import { maskReplayInput } from 'src/utils/sessionReplayPolicy';
import SkillsWorkspaceLayout from 'src/sections/skills/components/SkillsWorkspaceLayout';
import SkillsWebhooksPage, { webhookErrorMessage } from './SkillsWebhooksPage';

const api = vi.hoisted(() => ({ scope: {}, org: {}, workspace: {}, list: {}, pages: null, listCalls: [], deliveries: {}, create: vi.fn(), update: vi.fn(), ready: true }));
vi.mock('src/api/skills/testing', () => ({ useSkillV11Scope: () => api.scope }));
vi.mock('src/api/skills/context-campaigns', () => ({ campaignsContractReady: () => false, useContextCampaignAvailability: () => ({}) }));
vi.mock('src/api/skills/r3-spend', () => ({ spendPolicyReady: () => false }));
// The real readiness check reads the generated contract; the page is tested before and after it lists these routes.
vi.mock('src/api/skills/webhooks', () => ({
  WEBHOOKS_PAGE_SIZE: 25,
  webhooksReady: () => api.ready,
  useSkillWebhooks: (options) => {
    api.listCalls.push(options);
    return api.pages ? api.pages[options.page] : api.list;
  },
  useSkillWebhookDeliveries: () => api.deliveries,
  useCreateSkillWebhook: () => ({ mutateAsync: api.create, reset: vi.fn(), isPending: false }),
  useUpdateSkillWebhook: () => ({ mutateAsync: api.update, isPending: false }),
}));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => api.org }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => api.workspace }));
vi.mock('src/sections/falcon-ai/components/FalconAIFab', () => ({ useOpenFalconAI: () => () => undefined, FalconIcon: () => null }));

const endpoint = {
  id: '00000000-0000-4000-8000-0000000000e1', urlDisplay: 'https://receiver.invalid', urlRedacted: true,
  description: 'Release bot', eventTypes: ['skill.label.moved'], enabled: true, disabledAt: null, revision: 3,
  secretHint: 'a1b2', createdAt: '2026-12-01T00:00:00Z', updatedAt: '2026-12-01T00:00:00Z',
};
const delivery = {
  id: 'd1', eventId: 'e1', eventType: 'skill.label.moved', skillId: 's1', label: 'production', status: 'pending',
  attempts: 2, lastStatusCode: 500, lastErrorCode: 'http_error', nextAttemptAt: '2026-12-01T00:10:00Z',
  lastAttemptAt: '2026-12-01T00:08:00Z', deliveredAt: null, createdAt: '2026-12-01T00:00:00Z',
};
const page = (results) => ({ results, count: results.length, page: 1, pageSize: 25, totalPages: 1 });
const mount = (path = paths.dashboard.skills.root) => render(<HelmetProvider><MemoryRouter initialEntries={[path]}><Routes>
  <Route path="/dashboard/skills" element={<SkillsWorkspaceLayout />}>
    <Route index element={<div>Library</div>} />
    <Route path="webhooks" element={<SkillsWebhooksPage />} />
  </Route>
</Routes></MemoryRouter></HelmetProvider>);
const openFromMenu = () => {
  fireEvent.click(screen.getByRole('button', { name: 'More Skills pages' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Webhooks' }));
};
beforeEach(() => {
  api.ready = true;
  api.scope = { enabled: true, identity: 'org:workspace:user', scope: { organizationId: 'org', workspaceId: 'workspace' } };
  api.org = { isReady: true, currentOrganizationId: 'org', orgLevel: 1 };
  api.workspace = { isReady: true, currentWorkspaceId: 'workspace', wsLevel: 8 };
  api.list = { data: page([endpoint]), refetch: vi.fn() };
  api.pages = null;
  api.listCalls = [];
  api.deliveries = { data: page([delivery]), refetch: vi.fn() };
  api.create.mockReset();
  api.update.mockReset();
});
afterEach(cleanup);

it('admins reach webhooks from More and see endpoints without secrets, paths or query strings', () => {
  mount();
  openFromMenu();
  expect(screen.getByRole('heading', { name: 'Webhooks' })).toBeVisible();
  expect(screen.getByText('https://receiver.invalid/…')).toBeVisible();
  expect(screen.getByText('Secret ends a1b2')).toBeVisible();
  expect(screen.getByText('skill.label.moved')).toBeVisible();
});

it('shows the signing secret once and forgets it when the dialog closes', async () => {
  api.create.mockResolvedValue({ endpoint, secret: 'whsec_synthetic-secret', secretAvailable: true });
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  const dialog = screen.getByRole('dialog');
  expect(within(dialog).getByRole('button', { name: 'Add webhook' })).toBeDisabled();
  fireEvent.change(within(dialog).getByLabelText(/Endpoint URL/), { target: { value: ' https://receiver.invalid/hook ' } });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Add webhook' }));
  const secret = await screen.findByDisplayValue('whsec_synthetic-secret');
  expect(secret).toBeVisible();
  // Shown only as the field's value, which PostHog replay masks with the same
  // check its recorder runs.
  expect(screen.queryByText('whsec_synthetic-secret')).not.toBeInTheDocument();
  expect(secret).toHaveClass('ph-mask');
  expect(maskReplayInput(secret.value, secret)).toBe('*'.repeat('whsec_synthetic-secret'.length));
  expect(api.create).toHaveBeenCalledWith({ url: 'https://receiver.invalid/hook', description: '', eventTypes: ['skill.label.moved'], idempotencyKey: expect.stringMatching(/^[0-9a-f-]{36}$/) });
  fireEvent.click(screen.getByRole('button', { name: 'Done' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  expect(screen.queryByDisplayValue('whsec_synthetic-secret')).not.toBeInTheDocument();
  expect(screen.getByLabelText(/Endpoint URL/)).toHaveValue('');
});

it('says so on a replay that returns no secret', async () => {
  api.create.mockResolvedValue({ endpoint, secret: null, secretAvailable: false });
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  fireEvent.change(screen.getByLabelText(/Endpoint URL/), { target: { value: 'https://receiver.invalid/hook' } });
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Add webhook' }));
  expect(await screen.findByText(/already added/)).toBeVisible();
  expect(screen.queryByLabelText('Signing secret')).not.toBeInTheDocument();
});

it('cannot be dismissed while a create is pending, and the late secret never reaches a reopened form', async () => {
  let settle;
  api.create.mockImplementation(() => new Promise((resolve) => { settle = resolve; }));
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  const dialog = screen.getByRole('dialog');
  const urlField = within(dialog).getByLabelText(/Endpoint URL/);
  fireEvent.change(urlField, { target: { value: 'https://receiver.invalid/hook' } });
  // PostHog replay masks the typed URL with the same check its recorder runs.
  expect(urlField).toHaveClass('ph-mask');
  expect(maskReplayInput(urlField.value, urlField)).toBe('*'.repeat('https://receiver.invalid/hook'.length));
  fireEvent.click(within(dialog).getByRole('button', { name: 'Add webhook' }));
  await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeDisabled());
  // Escape and backdrop clicks are refused while the request is in flight.
  fireEvent.keyDown(dialog, { key: 'Escape' });
  const backdrop = document.querySelector('.MuiBackdrop-root');
  if (backdrop) fireEvent.click(backdrop);
  expect(screen.getByRole('dialog')).toBeInTheDocument();
  await act(async () => { settle({ endpoint, secret: 'whsec_late-secret', secretAvailable: true }); });
  expect(await screen.findByDisplayValue('whsec_late-secret')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'Done' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  expect(screen.queryByDisplayValue('whsec_late-secret')).not.toBeInTheDocument();
  expect(screen.getByLabelText(/Endpoint URL/)).toHaveValue('');
  expect(screen.getByRole('button', { name: 'Cancel' })).toBeEnabled();
});

it('tells receivers to deduplicate on the signed body, not the unsigned header', async () => {
  api.create.mockResolvedValue({ endpoint, secret: 'whsec_synthetic-secret', secretAvailable: true });
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  fireEvent.change(screen.getByLabelText(/Endpoint URL/), { target: { value: 'https://receiver.invalid/hook' } });
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Add webhook' }));
  expect(await screen.findByText(/deduplicate on the id inside the signed body/)).toBeVisible();
  expect(screen.getByText(/headers are not signed/)).toBeVisible();
});

it('pages through endpoints so every one stays reachable', () => {
  const later = { ...endpoint, id: '00000000-0000-4000-8000-0000000000e2', urlDisplay: 'https://older.invalid', urlRedacted: false, enabled: false };
  api.pages = {
    1: { data: { results: [endpoint], count: 26, page: 1, pageSize: 25, totalPages: 2 }, refetch: vi.fn() },
    2: { data: { results: [later], count: 26, page: 2, pageSize: 25, totalPages: 2 }, refetch: vi.fn() },
  };
  mount(paths.dashboard.skills.webhooks);
  expect(api.listCalls.at(-1)).toEqual({ page: 1, pageSize: 25 });
  expect(screen.queryByText('https://older.invalid')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Go to page 2' }));
  expect(api.listCalls.at(-1)).toEqual({ page: 2, pageSize: 25 });
  expect(screen.getByText('https://older.invalid')).toBeVisible();
  expect(screen.getByLabelText('Send events to https://older.invalid')).toBeInTheDocument();
});

it('turns a webhook off with the revision it was loaded at', async () => {
  api.update.mockResolvedValue({ ...endpoint, enabled: false, revision: 4 });
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByLabelText('Send events to https://receiver.invalid'));
  await waitFor(() => expect(api.update).toHaveBeenCalledOnce());
  expect(api.update).toHaveBeenCalledWith({ id: endpoint.id, enabled: false, revision: 3 });
});

it('explains a stale revision and an unavailable signing setup', async () => {
  api.update.mockRejectedValue({ statusCode: 409, code: 'webhook_conflict' });
  api.create.mockRejectedValue({ statusCode: 503, code: 'webhook_secret_unavailable' });
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByLabelText('Send events to https://receiver.invalid'));
  expect(await screen.findByText('This webhook changed since you loaded it. Reload and try again.')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  fireEvent.change(screen.getByLabelText(/Endpoint URL/), { target: { value: 'https://receiver.invalid/hook' } });
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Add webhook' }));
  expect(await screen.findByText(/Webhook signing isn't configured/)).toBeVisible();
  expect(screen.queryByLabelText('Signing secret')).not.toBeInTheDocument();
});

it('lists recent deliveries with a readable result', () => {
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Recent deliveries' }));
  const table = screen.getByRole('table', { name: 'Recent deliveries' });
  expect(within(table).getByText('production')).toBeVisible();
  expect(within(table).getByText('Rejected by receiver (500)')).toBeVisible();
});

it('shows loading, empty and load-failure states', () => {
  api.list = { isLoading: true };
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText('Loading webhooks…')).toBeVisible();
  cleanup();
  api.list = { data: page([]), refetch: vi.fn() };
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText(/No webhooks yet/)).toBeVisible();
  cleanup();
  const refetch = vi.fn();
  api.list = { isError: true, error: { statusCode: 500 }, refetch };
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(refetch).toHaveBeenCalled();
  cleanup();
  api.list = { isError: true, error: { statusCode: 403, code: 'webhook_operation_forbidden' }, refetch };
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText('Only workspace or organization admins can manage webhooks')).toBeVisible();
});

it('renders only the denial after the server refuses the list', () => {
  // The client still believes the user is an admin; the server is the authority.
  api.list = { isError: true, error: { statusCode: 403, code: 'webhook_operation_forbidden' }, refetch: vi.fn() };
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText('Only workspace or organization admins can manage webhooks')).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Add webhook' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByLabelText(/Endpoint URL/)).not.toBeInTheDocument();
  expect(api.create).not.toHaveBeenCalled();
});

it('mounts no settings control while the role is still unknown', () => {
  api.org = { isReady: true, currentOrganizationId: 'org', orgLevel: null };
  api.workspace = { isReady: true, currentWorkspaceId: 'workspace', wsLevel: null };
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText('Checking your access…')).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Add webhook' })).not.toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByLabelText(/Endpoint URL/)).not.toBeInTheDocument();
  expect(screen.queryByText('https://receiver.invalid/…')).not.toBeInTheDocument();
  // Nothing is listed for an undecided role either.
  expect(api.listCalls).toHaveLength(0);
});

it('blocks the page and the portalled dialog in Sentry Replay and keeps PostHog autocapture', () => {
  mount(paths.dashboard.skills.webhooks);
  const heading = screen.getByRole('heading', { name: 'Webhooks' });
  const root = heading.closest('[data-sentry-block]');
  expect(root).not.toBeNull();
  // PostHog autocapture skips everything under .ph-no-capture.
  expect(root.closest('.ph-no-capture')).toBeNull();
  expect(root.querySelector('.ph-no-capture')).toBeNull();
  // The switch's accessible name carries the endpoint origin; it sits under the Sentry block.
  const toggleInput = screen.getByLabelText('Send events to https://receiver.invalid');
  expect(root.contains(toggleInput)).toBe(true);
  // Autocapture records input attributes, so the origin is referenced by id, never held on the input.
  expect(toggleInput).not.toHaveAttribute('aria-label');
  expect(toggleInput.getAttribute('aria-labelledby')).toMatch(/^skills-webhook-.+-switch-label$/);
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  const dialog = screen.getByRole('dialog');
  // Portalled outside the page root, so it carries its own block.
  expect(root.contains(dialog)).toBe(false);
  const dialogRoot = dialog.closest('[data-sentry-block]');
  expect(dialogRoot).not.toBeNull();
  expect(dialogRoot.closest('.ph-no-capture')).toBeNull();
  expect(dialogRoot.querySelector('.ph-no-capture')).toBeNull();
});

it('hides the page from members and shows them who can manage it', () => {
  api.workspace.wsLevel = 3;
  mount();
  const more = screen.queryByRole('button', { name: 'More Skills pages' });
  if (more) fireEvent.click(more);
  expect(screen.queryByRole('menuitem', { name: 'Webhooks' })).not.toBeInTheDocument();
  cleanup();
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText('Only workspace or organization admins can manage webhooks')).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Add webhook' })).not.toBeInTheDocument();
});

it('offers nothing before the webhook contract is generated', () => {
  api.ready = false;
  mount();
  // More may still hold other admin pages; it never offers webhooks before their contract.
  const more = screen.queryByRole('button', { name: 'More Skills pages' });
  if (more) fireEvent.click(more);
  expect(screen.queryByRole('menuitem', { name: 'Webhooks' })).not.toBeInTheDocument();
  cleanup();
  mount(paths.dashboard.skills.webhooks);
  expect(screen.getByText("Webhooks aren't available in this workspace yet")).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Add webhook' })).not.toBeInTheDocument();
});

it('maps unknown failures to a neutral message', () => {
  expect(webhookErrorMessage({ statusCode: 500 })).toBe("Couldn't save the webhook. Nothing was changed.");
  expect(webhookErrorMessage({ statusCode: 400, code: 'invalid_webhook_url' })).toMatch(/public HTTPS URL/);
  expect(webhookErrorMessage({ statusCode: 503 })).toMatch(/isn't configured/);
});

it('defaults to label moves and allows lifecycle-only subscriptions', async () => {
  api.create.mockResolvedValue({ endpoint, secret: null, secretAvailable: false });
  mount(paths.dashboard.skills.webhooks);
  fireEvent.click(screen.getByRole('button', { name: 'Add webhook' }));
  const dialog = within(screen.getByRole('dialog'));
  fireEvent.change(dialog.getByLabelText(/Endpoint URL/), { target: { value: 'https://receiver.invalid/hook' } });
  const moves = dialog.getByRole('checkbox', { name: 'Label moved' });
  expect(moves).toBeChecked();
  fireEvent.click(moves);
  const submit = dialog.getByRole('button', { name: 'Add webhook' });
  expect(submit).toBeDisabled();
  fireEvent.click(dialog.getByRole('checkbox', { name: 'Version created' }));
  fireEvent.click(submit);
  await waitFor(() => expect(api.create).toHaveBeenCalledWith(expect.objectContaining({ eventTypes: ['skill.version.created'] })));
});
