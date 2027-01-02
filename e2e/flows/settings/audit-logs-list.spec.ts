import { request as pwRequest } from '@playwright/test';
import { test as base, expect, ScopeActors } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';

// Audit Logs is Enterprise-gated in OSS; use e2e-licensed-* org owners here
// (settings_e2e.py E2E_LICENSED_FEATURES) while keeping ordinary orgs locked for SET-E2E-009.
const test = base.extend({
  scopeActors: async ({}, use, testInfo) => {
    const scopes = new ScopeActors(`licensed-audit-${testInfo.workerIndex}-${Date.now().toString(36)}`);
    try {
      await scopes.provision();
      await testInfo.attach('seeded-scopes', { contentType: 'application/json', body: JSON.stringify(scopes.evidence()) });
      await use(scopes);
    } finally {
      await testInfo.attach('scope-api-receipt', { contentType: 'application/json', body: JSON.stringify(scopes.evidence()) });
      await scopes.dispose();
    }
  },
});

// tfc/urls.py name="audit-log-list"; accounts/views/audit_logs.py:AuditLogListView.
const AUDIT_LOGS = '/api/audit-logs/';
const ORGANIZATION_AUDIT_LOGS = '/accounts/organization/audit-logs/';
// model_hub/views/dataset_audit.py:DatasetAuditView, read by the Workspace tab of Settings > Audit log.
const SCOPED_AUDIT = '/model-hub/audit/';
// AuditLogPagination.max_page_size; a fresh pair of organizations has far fewer events.
const PAGE = { limit: 100 };
// accounts/models/audit_log.py:AuditAction and AuditScope.
const WORKSPACE_CREATED = 'workspace.created';
const INVITE_ACCEPTED = 'invite.accepted';
// accounts/views/audit_logs.py:AuditLogSerializer.Meta.fields, in order: a summary
// without the changes or metadata snapshots.
const FIELDS = ['id', 'created_at', 'action', 'scope', 'actor_id', 'target_id'];
// AuditLogListView's PermissionDenied message for a non-admin or a foreign organization.
const REFUSED = 'Organization admin access required.';

interface AuditRow {
  id: string; created_at: string; action: string; scope: string;
  actor_id: string | null; target_id: string;
}
// tfc/utils/pagination.py:ExtendedPageNumberPagination.
interface AuditPage {
  count: number; next: string | null; previous: string | null;
  results: AuditRow[]; total_pages: number; current_page: number;
}
interface Refusal { detail?: string; results?: unknown }
// tfc/ee_gating.py:FeatureUnavailable through the API error envelope.
interface Locked { error?: { detail?: { feature?: string } }; results?: unknown }

test('SET-E2E-013: an organization admin lists its audit events and a member, another organization or an unlicensed one is refused', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-013',
    area: 'settings',
    userGoal: "An organization admin reads the organization's audit events through the API, newest first and limited to that organization, while a Member of the organization and the admin of another organization are refused",
    steps: [
      'seed two licensed organizations, an extra workspace and an accepted Member invitation through the public API (lib/scope-actors.ts)',
      "as organization A's owner, list /api/audit-logs/",
      "as organization B's owner, list /api/audit-logs/ for organization B",
      "as organization A's Member, list /api/audit-logs/",
      "as organization B's owner, select organization A with X-Organization-Id and list /api/audit-logs/",
      'as the owner of an ordinary (unlicensed) organization, request both audit log lists and the workspace and organization scopes of /model-hub/audit/',
    ],
    backendChecks: [
      "the admin's list is exactly accounts_audit_log's rows for organization A, newest first, each with only the summary fields",
      "it carries the minted workspace.created row for the extra workspace (actor: owner A) and the Member's invite.accepted row (actor: the Member)",
      "organization B's list is exactly its own rows and carries none of organization A's",
      'the Member and the foreign admin get 403 "Organization admin access required." and no results',
      'both lists and both scopes return the same 402 for audit_logs with no events for the unlicensed owner',
    ],
  }),
}, async ({ scopeActors, scopeProbe }, testInfo) => {
  // Provisioning three orgs and two invitations, then eight API reads.
  test.setTimeout(180_000);
  const ownerA = scopeActors.ownerA;
  const ownerB = scopeActors.ownerB;
  const member = scopeActors.member;
  const workspace = scopeActors.emptyWorkspace;
  expect(ownerA.email.startsWith('e2e-licensed-'), ownerA.email).toBe(true);
  expect(ownerB.email.startsWith('e2e-licensed-'), ownerB.email).toBe(true);
  await testInfo.attach('seeded-audit-anchors', { contentType: 'application/json', body: JSON.stringify({
    organizationA: ownerA.organizationId, organizationB: ownerB.organizationId,
    ownerA: ownerA.userId, member: member.userId, workspace: workspace.id,
  }) });

  const stored = async (organizationId: string) => (await scopeProbe.pg<{ id: string }>(
    `SELECT id::text AS id FROM accounts_audit_log
      WHERE organization_id = $1 AND deleted = false
      ORDER BY created_at DESC, id DESC`, [organizationId])).map(row => row.id);

  let listedA: AuditRow[] = [];
  await test.step('api: the admin of organization A lists exactly its events, newest first', async () => {
    const response = await scopeActors.send<AuditPage>(ownerA, 'GET', AUDIT_LOGS, undefined, PAGE);
    expect(response.status, JSON.stringify(response.body)).toBe(200);
    listedA = response.body.results;
    const rowsA = await stored(ownerA.organizationId);
    await testInfo.attach('organization-a-events', { contentType: 'application/json',
      body: JSON.stringify({ listed: listedA, stored: rowsA }) });
    expect(response.body.count).toBe(rowsA.length);
    expect(listedA.map(row => row.id)).toEqual(rowsA);
    for (const row of listedA) expect(Object.keys(row)).toEqual(FIELDS);
  });

  await test.step('api: the minted workspace and accepted invitation appear with their actors', async () => {
    expect(listedA.filter(row => row.target_id === workspace.id).map(
      ({ action, scope, actor_id }) => ({ action, scope, actor_id }))).toEqual([
      { action: WORKSPACE_CREATED, scope: 'workspace', actor_id: ownerA.userId },
    ]);
    expect(listedA.filter(row => row.target_id === member.userId && row.action === INVITE_ACCEPTED).map(
      ({ scope, actor_id }) => ({ scope, actor_id }))).toEqual([
      { scope: 'organization', actor_id: member.userId },
    ]);
  });

  await test.step("api: organization B's admin lists only organization B's events", async () => {
    const response = await scopeActors.send<AuditPage>(ownerB, 'GET', AUDIT_LOGS, undefined, PAGE);
    expect(response.status, JSON.stringify(response.body)).toBe(200);
    const idsB = response.body.results.map(row => row.id);
    expect(idsB).toEqual(await stored(ownerB.organizationId));
    const idsA = new Set(listedA.map(row => row.id));
    expect(idsB.filter(id => idsA.has(id))).toEqual([]);
    expect(response.body.results.filter(row => row.target_id === workspace.id || row.target_id === member.userId))
      .toEqual([]);
  });

  await test.step("api: a Member of organization A is refused the organization's events", async () => {
    const response = await scopeActors.send<Refusal>(member, 'GET', AUDIT_LOGS, undefined, PAGE);
    expect(response.status, JSON.stringify(response.body)).toBe(403);
    expect(response.body.results).toBeUndefined();
    expect(response.body.detail).toBe(REFUSED);
  });

  await test.step("api: organization B's admin cannot select organization A", async () => {
    const response = await scopeActors.send<Refusal>({ ...ownerB, organizationId: ownerA.organizationId },
      'GET', AUDIT_LOGS, undefined, PAGE);
    expect(response.status, JSON.stringify(response.body)).toBe(403);
    expect(response.body.results).toBeUndefined();
  });

  await test.step('api: the owner of an unlicensed organization is refused the feature', async () => {
    const req = await pwRequest.newContext({ baseURL: E2E.apiUrl });
    try {
      const ordinary = await provisionActor(req, `audit-unlicensed-w${testInfo.workerIndex}`);
      expect(ordinary.email.startsWith('e2e-licensed-'), ordinary.email).toBe(false);
      await testInfo.attach('seeded-unlicensed-organization', { contentType: 'application/json',
        body: JSON.stringify({ organization: ordinary.organizationId }) });
      const response = await ordinary.api.request<Locked>('get', AUDIT_LOGS, { params: PAGE });
      expect(response.status, JSON.stringify(response.body)).toBe(402);
      expect(response.body.error?.detail?.feature).toBe('audit_logs');
      expect(response.body.results).toBeUndefined();
      const reader = await ordinary.api.request<Locked>('get', ORGANIZATION_AUDIT_LOGS, { params: PAGE });
      expect(reader.status).toBe(402);
      expect(reader.body).toEqual(response.body);
      for (const scope of [`workspace:${ordinary.workspaceId}`, `organization:${ordinary.organizationId}`]) {
        const scoped = await ordinary.api.request<Locked>('get', SCOPED_AUDIT, { params: { scope } });
        expect(scoped.status, scope).toBe(402);
        expect(scoped.body, scope).toEqual(response.body);
      }
    } finally {
      await req.dispose();
    }
  });
});
