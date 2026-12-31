import { describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { skillsAccess, useSkillsAccess } from './access';

const hooks = vi.hoisted(() => ({ scope: {}, org: {}, workspace: {} }));
vi.mock('src/api/skills/testing', () => ({ useSkillV11Scope: () => ({ scope: hooks.scope }) }));
vi.mock('src/contexts/OrganizationContext', () => ({ useOrganization: () => hooks.org }));
vi.mock('src/contexts/WorkspaceContext', () => ({ useWorkspace: () => hooks.workspace }));

const scope = { organizationId: 'org', workspaceId: 'ws' };
const at = (orgLevel, wsLevel, overrides = {}) => skillsAccess({
  scope,
  organization: { isReady: true, currentOrganizationId: 'org', orgLevel, ...overrides.organization },
  workspace: { isReady: true, currentWorkspaceId: 'ws', wsLevel, ...overrides.workspace },
});

describe('skillsAccess', () => {
  it.each([
    [1, null, { level: 1, isViewer: true, canWrite: false, canAdmin: false }],
    [null, 3, { level: 3, isViewer: false, canWrite: true, canAdmin: false }],
    [1, 8, { level: 8, isViewer: false, canWrite: true, canAdmin: true }],
    [15, 1, { level: 15, isViewer: false, canWrite: true, canAdmin: true }],
  ])('uses the higher of org level %s and workspace level %s', (orgLevel, wsLevel, expected) => {
    expect(at(orgLevel, wsLevel)).toEqual({ sameScope: true, ready: true, ...expected });
  });
  it('makes an organization Member who is a Viewer in the selected workspace a viewer, as the server write gate does', () => {
    // user-info reports wsLevel as the higher of both levels (3 here); the workspace role is what tells them apart.
    const viewer = { sameScope: true, ready: true, level: 1, isViewer: true, canWrite: false, canAdmin: false };
    expect(at(3, 3, { workspace: { currentWorkspaceRole: 'workspace_viewer' } })).toEqual(viewer);
    expect(at(3, 3, { workspace: { currentWorkspaceRole: 'Workspace Viewer' } })).toEqual(viewer);
    expect(at(3, 3, { workspace: { currentWorkspaceRole: 'Viewer' } })).toEqual(viewer);
    expect(at(1, 1, { workspace: { currentWorkspaceRole: 'workspace_viewer' } })).toEqual(viewer);
  });
  it('gives an Operator in the selected workspace no write access, as the server write gate does', () => {
    const operator = { sameScope: true, ready: true, level: 2, isViewer: true, canWrite: false, canAdmin: false };
    expect(at(3, 3, { workspace: { currentWorkspaceRole: 'workspace_operator' } })).toEqual(operator);
    expect(at(3, 3, { workspace: { currentWorkspaceRole: 'Workspace Operator' } })).toEqual(operator);
    expect(at(2, 2, { workspace: { currentWorkspaceRole: 'workspace_operator' } })).toEqual(operator);
  });
  it.each([
    [3, 3, 'workspace_member', { level: 3, isViewer: false, canWrite: true, canAdmin: false }],
    [1, 3, 'workspace_member', { level: 3, isViewer: false, canWrite: true, canAdmin: false }],
    [3, 8, 'workspace_admin', { level: 8, isViewer: false, canWrite: true, canAdmin: true }],
    [8, 8, 'workspace_viewer', { level: 8, isViewer: false, canWrite: true, canAdmin: true }],
    [15, 15, 'Owner', { level: 15, isViewer: false, canWrite: true, canAdmin: true }],
  ])('uses the workspace role below org Admin and the higher level from Admin up; org %s, workspace level %s, role %s', (orgLevel, wsLevel, role, expected) => {
    expect(at(orgLevel, wsLevel, { workspace: { currentWorkspaceRole: role } })).toEqual({ sameScope: true, ready: true, ...expected });
  });
  it('decides nothing while contexts load, levels are unknown, or the role belongs to another scope', () => {
    const undecided = { sameScope: false, ready: false, level: 0, isViewer: false, canWrite: false, canAdmin: false };
    expect(at(8, 8, { organization: { isReady: false } })).toEqual(undecided);
    expect(at(null, null)).toEqual({ ...undecided, sameScope: true });
    expect(at(8, 8, { workspace: { currentWorkspaceId: 'old-ws' } })).toEqual(undecided);
    expect(at(8, 8, { organization: { currentOrganizationId: 'other-org' } })).toEqual(undecided);
    expect(skillsAccess({ scope: {}, organization: { isReady: true }, workspace: { isReady: true, wsLevel: 8 } })).toEqual(undecided);
  });
  it('reads the live Skills scope and selected contexts through the hook', () => {
    hooks.scope = scope;
    hooks.org = { isReady: true, currentOrganizationId: 'org', orgLevel: 1 };
    hooks.workspace = { isReady: true, currentWorkspaceId: 'ws', wsLevel: 1 };
    const { result, rerender } = renderHook(() => useSkillsAccess());
    expect(result.current).toMatchObject({ ready: true, isViewer: true, canWrite: false });
    hooks.workspace = { ...hooks.workspace, wsLevel: 8 };
    rerender();
    expect(result.current).toMatchObject({ isViewer: false, canWrite: true, canAdmin: true });
  });
  it('reads the selected workspace role through the hook', () => {
    hooks.scope = scope;
    hooks.org = { isReady: true, currentOrganizationId: 'org', orgLevel: 3 };
    hooks.workspace = { isReady: true, currentWorkspaceId: 'ws', wsLevel: 3, currentWorkspaceRole: 'workspace_viewer' };
    const { result, rerender } = renderHook(() => useSkillsAccess());
    expect(result.current).toMatchObject({ ready: true, isViewer: true, canWrite: false });
    hooks.workspace = { ...hooks.workspace, currentWorkspaceRole: 'workspace_member' };
    rerender();
    expect(result.current).toMatchObject({ isViewer: false, canWrite: true, canAdmin: false });
  });
});
