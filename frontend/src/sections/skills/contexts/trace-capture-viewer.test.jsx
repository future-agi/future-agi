// A span is saved as a test case by people who can write to the workspace (can_publish in
// services/skills_hub/v12/releases.py). A Viewer's button is off, with the reason.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import ContextTraceCaptureAction from './ContextTraceCaptureAction';

const REASON = "Viewers can't save test cases. Ask a workspace admin for edit access.";
const scope = vi.hoisted(() => ({ organizationId: 'org', workspaceId: 'ws', userId: 'user' }));
const state = vi.hoisted(() => ({ role: null, orgLevel: null, ready: true }));
vi.mock('src/api/skills/testing', () => ({ useSkillV11Scope: () => ({ enabled: true, identity: 'scope', scope }) }));
vi.mock('src/api/skills/context-authoring', () => ({
  useContexts: () => ({ data: { totalPages: 1, results: [{ id: 'context', name: 'Refund policy' }] } }),
  useContextDetail: () => ({}),
}));
vi.mock('./ContextCaptureController', () => ({ default: () => null }));
// What user-info reports: the organization level, and the role held in the selected workspace.
vi.mock('src/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ isReady: state.ready, currentOrganizationId: 'org', orgLevel: state.orgLevel }),
}));
vi.mock('src/contexts/WorkspaceContext', () => ({
  useWorkspace: () => ({ isReady: state.ready, currentWorkspaceId: 'ws', currentWorkspaceRole: state.role, wsLevel: null }),
}));
afterEach(cleanup);

const show = (patch) => {
  Object.assign(state, { role: null, orgLevel: 1, ready: true }, patch);
  render(<ContextTraceCaptureAction traceRef={{ projectId: 'project', traceId: 'trace', spanId: 'span', startTime: '2026-11-10T00:00:00Z' }} />);
  return screen.getByRole('button', { name: 'Save as test case' });
};

it.each([{ role: 'workspace_viewer' }, { role: 'Viewer' }, { role: 'workspace_viewer', orgLevel: 3 }])('is off with the reason for %j', (person) => {
  expect(show(person)).toBeDisabled();
  expect(screen.getByLabelText(REASON)).toBeInTheDocument();
});
it.each([{ role: 'workspace_member', orgLevel: 3 }, { role: 'workspace_admin' }, { role: 'workspace_viewer', orgLevel: 15 }, { role: 'workspace_viewer', ready: false }])('opens for %j', (person) => {
  fireEvent.click(show(person));
  expect(screen.getByRole('dialog')).toBeInTheDocument();
  expect(screen.queryByLabelText(REASON)).not.toBeInTheDocument();
});
