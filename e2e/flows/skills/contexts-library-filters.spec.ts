import { randomUUID } from 'node:crypto';
import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import type { ScopeActor } from '../../lib/scope-actors';
import { signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// model_hub/urls_skills_hub.py: publish/ (SkillPushView), plus the included urls_skills_context_authoring.py
// (contexts/...) and urls_skills_release_requests.py (release-requests/...).
const API = '/model-hub/skills/';
// frontend/src/api/skills/context-authoring.js:contextEndpoints.list; views/skills_context_authoring.py:ContextListView.get.
const CONTEXTS = `${API}contexts/`;
// lib/page-sign-in.ts ORG_SETUP: accounts/views/workspace_management.py ManageTeamView.post names the
// organization and clears Organization.is_new, so signing in lands in the app instead of /auth/jwt/setup-org.
const ORG_SETUP = '/accounts/team/users/';
// accounts/urls.py workspace/switch/; serializers/workspace.py takes new_workspace_id (as flows/auth/default-workspace-switch.spec.ts).
const SWITCH = '/accounts/workspace/switch/';
// README first-paint budget, not CDC: every write below is acknowledged before it is read.
const UI_READY = 60_000;
// The word in B's and C's names and nowhere else seeded. ContextListView.get matches search against the
// name or the description, ignoring case, so no description below holds it.
const TOKEN = 'relay';
// The owned instructions file, as SKILLS-E2E-062 (j6-reviewed-rollback.spec.ts) creates its context.
const AGENTS_MD = '# Synthetic agent context\nSynthetic fixture only; do not execute.\n';

type Envelope<T> = { status: boolean; result: T };
// serializers/skills_hub_v12.py:ContextSummary; serializers/skills_context_authoring.py:ContextPage.
type Summary = { id: string; name: string; tags: string[]; latest_version: number | null; labels: { name: string; version: number }[] };
type ContextPage = { count: number; page: number; page_size: number; total_pages: number; results: Summary[] };
// skills_context_authoring.py:Receipt, DependencyPlan; skills_hub_v12.py:HeadReview; skills_context_authoring.py:Draft.
type Receipt = { context_id: string; revision: number };
type Plan = { fingerprint: string };
type HeadReview = { draft_revision: number; candidate_digest: string; expected_head_version: number | null; review_fingerprint: string };
type Acknowledged = { revision: number; review_fingerprint: string };
type Version = { id: string; number: number };
// serializers/skills_hub.py:PublishResult, for a leaf skill and for a context version.
type Published = { skill: { id: string }; version: Version };
// serializers/skills_release_requests.py:Packet, RequestReceipt.
type Packet = { packet: unknown; fingerprint: string };
type RequestReceipt = { id: string; revision: number; status: string };
type Seeded = { id: string; name: string; version: Version };

const sorted = (values: string[]) => [...values].sort();
const ids = (found: ContextPage) => found.results.map(row => row.id);

test('SKILLS-E2E-006: a developer narrows the Agent contexts library by tag and release label, searches within a tag and sorts by name', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-006', area: 'skills',
    userGoal: 'A developer finds agent contexts in the Agent contexts library by one tag and one release label from the Filter panel, narrows them further with a name search, clears the filter chips while keeping the search, and sorts the result by name',
    steps: [
      'publish three agent contexts through the authoring and release-request APIs: A tagged support with production on v1, B tagged billing with staging on v1, C tagged support with no label',
      'sign in through the sign-in page, open Skills from the sidebar and then the Agent contexts tab, and see all three contexts',
      'open Filter, see the Basic and Query tabs and only the Tag and Label properties, choose Tag, pick support, and see only A and C',
      'click the Tag chip, add a Label row in the panel that opens beside the chip, pick production, and see only A',
      'remove the Label chip with its × and see A and C again',
      'type relay, a word in the names of B and C, into the search box and, with the tag still set, see only C',
      'press Clear on the chip strip: the search text stays in the box, the chips are gone, and C and B are listed',
      'click the Name header and see B before C',
    ],
    backendChecks: [
      'the three contexts are the whole library of a new workspace, each published at v1, with production on A, staging on B and no label on C',
      'the library list request carries the signed-in workspace, and its response holds exactly the three ids',
      'the UI sends tag=support and the list response holds exactly the A and C ids',
      'the UI sends tag=support with label=production and the list response holds only the A id',
      'the UI sends search=relay with tag=support and the list response holds only the C id',
      'after Clear the UI sends search=relay with no tag and no label, newest first, and the list response holds C then B',
      'the Name header sends sort=name and order=asc and the list response holds B then C',
      'the list API called directly with each of those params, and with label=staging, returns the same ids',
    ],
  }),
}, async ({ page, scopeActors }, testInfo) => {
  // (3 seed + 2 sign-in + 8 UI + 1 API) stages × 60 s, plus 120 s for the scope actors' provisioning and cleanup.
  test.setTimeout(14 * UI_READY + 120_000);
  // A label on an agent context moves only through a release request that an assigned reviewer other than its
  // author approves (services/skills_hub/r3/release_requests.py submit_release_request, decide_release_request).
  // The leaf label route serves skills only (selectors/skills_hub.py:skills_for_request_scope) and a context publish
  // takes no labels (serializers/skills_hub_v12.py:ContextPublish). So the member authors and requests, and owner A
  // approves and executes, as SKILLS-E2E-062 does. The release preview takes any label name matching
  // ^[a-z0-9][a-z0-9-]{0,39}$ (serializers/skills_release_requests.py:Preview), so B gets staging.
  // Owner A's default workspace is new for this test, so these contexts are its whole library and exact sets hold.
  const author = scopeActors.member;
  const owner = scopeActors.ownerA;
  // Only the provisioned owner carries a password to type on the sign-in page.
  const [ownerAccount] = scopeActors.owners;
  const prefix = `e2e-ctxlib6-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // serializers/skills_context_authoring.py:Create name ^[a-z0-9][a-z0-9-]{0,63}$. Name order is a, b, c.
  const names = { a: `${prefix}-a-desk`, b: `${prefix}-b-${TOKEN}`, c: `${prefix}-c-${TOKEN}` };

  // Seeding writes, through the endpoints the product calls (SKILLS-E2E-062's request shape).
  // Through the actor's own client (lib/api-client.ts ApiClient.request), which carries its token, organization and
  // workspace and reads a non-JSON error body as text, so a failed write still names its status.
  const api = async <T>(actor: ScopeActor, method: string, path: string, data?: unknown): Promise<T> => {
    const verb = method.toLowerCase() as Parameters<ScopeActor['api']['request']>[0];
    const { status, body } = await actor.api.request<Envelope<T>>(verb, `${API}${path}`, {
      data, headers: { 'Idempotency-Key': randomUUID() },
    });
    expect(status >= 200 && status < 300, `${method} ${path}: ${status} ${JSON.stringify(body)}`).toBeTruthy();
    return body.result;
  };
  // The list read as owner A, the signed-in user.
  const list = async (params: Record<string, string> = {}): Promise<ContextPage> => {
    const body = await owner.api.get<Envelope<ContextPage>>(CONTEXTS, params);
    expect(body.status).toBe(true);
    return body.result;
  };

  const sent = (response: Response) => new URL(response.url()).searchParams;
  // The library's list read (api/skills/context-authoring.js:useContexts), not a detail or capabilities read.
  const isList = (response: Response) =>
    new URL(response.url()).pathname.endsWith(CONTEXTS) && response.request().method() === 'GET';
  const listResponse = (match: (query: URLSearchParams) => boolean) =>
    page.waitForResponse(response => isList(response) && match(sent(response)), { timeout: UI_READY });
  const read = async (response: Response): Promise<ContextPage> => {
    expect(response.status()).toBe(200);
    return ((await response.json()) as Envelope<ContextPage>).result;
  };

  // ContextLibraryView.jsx: the table is labelled "Agent contexts" and each row's name is a Link rendered as a
  // button in its first cell; the last cell holds the "Actions for <name>" button.
  const listed = page.getByRole('table', { name: 'Agent contexts', exact: true })
    .locator('tbody tr > td:first-child').getByRole('button');
  const rowNames = async () => sorted(await listed.allTextContents());
  // FilterTrigger.jsx: named "Filter", with the active-filter count after it once one is set.
  const filterButton = page.getByRole('button', { name: /^Filter/ });
  // TraceFilterPanel.jsx: the panel is a Popover with its Basic and Query tabs at the top.
  const panel = page.locator('.MuiPopover-paper').filter({ has: page.getByRole('tab', { name: 'Basic', exact: true }) });
  // FilterChips.jsx: each chip carries its filter key (contextFilters.js:filterChips column_id) as its column.
  const chips = page.locator('[data-filter-chip-column]');
  const tagChip = page.locator('[data-filter-chip-column="tag"]');
  const labelChip = page.locator('[data-filter-chip-column="label"]');
  const search = page.getByRole('textbox', { name: 'Search agent contexts', exact: true });
  // A picked value leaves its value list open, and that list takes the first Escape for itself
  // (TraceFilterPanel.jsx ValuePicker); the second Escape closes the panel.
  const closePanel = async () => {
    await page.keyboard.press('Escape');
    await expect(page.locator('[data-filter-value-options-list]')).toBeHidden({ timeout: UI_READY });
    await page.keyboard.press('Escape');
    await expect(filterButton).toHaveAttribute('aria-expanded', 'false', { timeout: UI_READY });
  };

  const { a, b, c } = await test.step('Publish three agent contexts: A in production, B in staging, C with no label', async () => {
    expect(prefix.includes(TOKEN)).toBe(false);
    expect(ownerAccount.email).toBe(owner.email);
    expect((await list()).results).toEqual([]);
    // One leaf skill for every context to link at v1, published by owner A without labels (SKILLS-E2E-062).
    const leaf = await api<Published>(owner, 'POST', 'publish/', {
      files: [{ path: 'SKILL.md', content: `---\nname: ${prefix}-leaf\ndescription: Apply the synthetic support desk policy.\n---\nSynthetic fixture only; do not execute.\n` }],
      labels: [], expected_release_revision: 0, acknowledge_warnings: true,
    });
    expect(leaf.version.number).toBe(1);
    // Create, link, review the head, acknowledge it and publish v1, as SKILLS-E2E-062 publishes its first version.
    const seedContext = async (name: string, tags: string[], description: string): Promise<Seeded> => {
      const created = await api<Receipt>(author, 'POST', 'contexts/', { name, description, tags, files: [{ path: 'AGENTS.md', content: AGENTS_MD }] });
      const root = `contexts/${created.context_id}/`;
      const links = { revision: created.revision, links: [{ skill_id: leaf.skill.id, selector: { version: 1 } }], refresh_skill_ids: [] };
      const plan = await api<Plan>(author, 'POST', `${root}dependencies/preview/`, links);
      const applied = await api<Receipt>(author, 'POST', `${root}dependencies/apply/`, { ...links, expected_fingerprint: plan.fingerprint });
      const head = await api<HeadReview>(author, 'POST', `${root}draft/head-review/`, { revision: applied.revision });
      const fields = { revision: head.draft_revision, expected_digest: head.candidate_digest,
        expected_head_version: head.expected_head_version, review_fingerprint: head.review_fingerprint };
      const ack = await api<Acknowledged>(author, 'POST', `${root}draft/acknowledge-head/`, fields);
      const published = await api<Published>(author, 'POST', `${root}draft/publish/`, { ...fields, revision: ack.revision,
        review_fingerprint: ack.review_fingerprint, base_version: null, note: '', acknowledge_warnings: true });
      expect(published.version.number).toBe(1);
      return { id: created.context_id, name, version: published.version };
    };
    // Preview, request owner A's review, approve and execute: the release-request path of SKILLS-E2E-062's move().
    const move = async (context: Seeded, label: string) => {
      const preview = await api<Packet>(author, 'POST', 'release-requests/preview/', {
        resource_id: context.id, kind: 'agent_context', candidate_version_id: context.version.id,
        label, target: null, evidence: [], external_pipeline: null,
      });
      const submitted = await api<RequestReceipt>(author, 'POST', 'release-requests/', {
        packet: preview.packet, expected_fingerprint: preview.fingerprint, recipient_ids: [owner.userId], revision: 0,
      });
      await api(owner, 'POST', `release-requests/${submitted.id}/decisions/`, { revision: submitted.revision,
        expected_fingerprint: preview.fingerprint, decision: 'approve', comment: 'Synthetic library filter fixture' });
      await api(owner, 'POST', `release-requests/${submitted.id}/execute/`, { revision: submitted.revision,
        expected_fingerprint: preview.fingerprint });
    };
    // Each context is written in full before the next is created, and C last, so newest first reads C, B, A.
    const seededA = await seedContext(names.a, ['support'], 'Synthetic support desk instructions for the library filter flow.');
    await move(seededA, 'production');
    const seededB = await seedContext(names.b, ['billing'], 'Synthetic billing instructions for the library filter flow.');
    await move(seededB, 'staging');
    const seededC = await seedContext(names.c, ['support'], 'Synthetic support escalation instructions for the library filter flow.');
    await testInfo.attach('contexts-library-fixtures', { contentType: 'application/json', body: JSON.stringify({
      leafId: leaf.skill.id, contexts: [seededA, seededB, seededC], organizationId: owner.organizationId, workspaceId: owner.workspaceId,
    }) });
    const all = await list();
    expect(sorted(ids(all))).toEqual(sorted([seededA.id, seededB.id, seededC.id]));
    const row = (id: string) => all.results.find(item => item.id === id)!;
    expect([seededA, seededB, seededC].map(item => [row(item.id).tags, row(item.id).latest_version,
      row(item.id).labels.map(label => [label.name, label.version])]))
      .toEqual([[['support'], 1, [['production', 1]]], [['billing'], 1, [['staging', 1]]], [['support'], 1, []]]);
    // Owner A signs in next; name the organization, as the page sign-in actor's setup does (lib/page-sign-in.ts).
    await owner.api.post(ORG_SETUP, { org_name: `${prefix}-org` });
    // Owner A also has a seat in the fixture's empty workspace (lib/scope-actors.ts), and with no saved choice the
    // sign-in's user-info falls back to an unordered first membership (tfc authentication.py), so it could land
    // there. Save the seeded workspace as owner A's choice through the product's workspace switch
    // (accounts/urls.py workspace/switch/, workspace_management.py saves it to the user's config). The library
    // request's X-Workspace-Id below proves where the browser landed.
    await owner.api.post(SWITCH, { new_workspace_id: owner.workspaceId });
    // About thirty sequential writes in this step; SKILLS-E2E-062 gives the same kind of setup 180 s.
    return { a: seededA, b: seededB, c: seededC };
  }, { timeout: 3 * UI_READY });

  await test.step('Sign in through the sign-in page as owner A', async () => {
    // At this width the table shows its headers; phones sort from a select instead.
    await page.setViewportSize({ width: 1440, height: 900 });
    page.setDefaultTimeout(UI_READY);
    await signInThroughPage(page, ownerAccount);
  }, { timeout: 2 * UI_READY });

  // Two page loads, so two steps: each has its own first-paint budget (README "UI_READY").
  const contextsTab = page.getByRole('navigation', { name: 'Skills navigation', exact: true })
    .getByRole('tab', { name: 'Agent contexts', exact: true });
  await test.step('Open Skills from the sidebar', async () => {
    // layouts/dashboard/config-navigation.jsx "Skills", in the sidebar's "Main" nav (nav-section-vertical.jsx).
    await page.getByRole('navigation', { name: 'Main', exact: true }).getByRole('link', { name: 'Skills', exact: true }).click();
    // SkillsWorkspaceLayout.jsx: the "Agent contexts" tab in the "Skills navigation" nav.
    await expect(contextsTab).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('Open Agent contexts and see all three contexts', async () => {
    // ContextAuthoringController.jsx Library: the first read is page 1, newest first, with no search, tag or label.
    const responsePromise = listResponse(query => query.get('sort') === 'updated' && query.get('order') === 'desc'
      && !query.get('search') && !query.get('tag') && !query.get('label'));
    await contextsTab.click();
    const response = await responsePromise;
    // api/skills/testing.js:useSkillV11Scope names the workspace on every read: owner A's, where the contexts are.
    expect(response.request().headers()['x-workspace-id']).toBe(owner.workspaceId);
    expect(sorted(ids(await read(response)))).toEqual(sorted([a.id, b.id, c.id]));
    await expect(page.getByRole('heading', { name: 'Agent contexts', exact: true })).toBeVisible({ timeout: UI_READY });
    await expect.poll(rowNames, { timeout: UI_READY }).toEqual(sorted([names.a, names.b, names.c]));
    // ContextLibraryView.jsx summary line: the whole inventory, A in production, and no draft of owner A's.
    await expect(page.getByText('3 contexts · 1 in production · 0 drafts', { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('Filter by Tag support', async () => {
    // With no filter set the trigger is named "Filter" alone.
    await page.getByRole('button', { name: 'Filter', exact: true }).click();
    await expect(panel.getByRole('tab')).toHaveText(['Basic', 'Query'], { timeout: UI_READY });
    // The panel opens on one empty row whose property picker reads "Property".
    await panel.getByRole('button', { name: 'Property', exact: true }).click();
    // contextFilters.js:filterFields offers Tag and Label, nothing else.
    await expect(page.locator('[data-filter-property-option]')).toHaveCount(2, { timeout: UI_READY });
    await expect(page.locator('[data-filter-property-option="tag"][data-filter-property-label="Tag"]')).toHaveCount(1, { timeout: UI_READY });
    await expect(page.locator('[data-filter-property-option="label"][data-filter-property-label="Label"]')).toHaveCount(1, { timeout: UI_READY });
    await page.locator('[data-filter-property-option="tag"]').click();
    // The Tag row lists the loaded rows' tags; picking one applies it at once.
    await page.locator('[data-filter-value-trigger="tag"]').click();
    const responsePromise = listResponse(query => query.get('tag') === 'support' && !query.get('label'));
    await page.locator('[data-filter-value-option="support"]').click();
    const body = await read(await responsePromise);
    expect(sorted(ids(body))).toEqual(sorted([a.id, c.id]));
    expect(body.count).toBe(2);
    await closePanel();
    await expect.poll(rowNames, { timeout: UI_READY }).toEqual(sorted([names.a, names.c]));
    await expect(chips).toHaveCount(1, { timeout: UI_READY });
    // FilterChips prints a one-value "in" as "=".
    await expect(tagChip).toHaveText(/^Tag\s*=\s*support$/, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('Open the panel from the Tag chip and add Label production', async () => {
    // ContextLibraryView.jsx openPanelAt: a chip opens the panel anchored to itself.
    await tagChip.click();
    await expect(page.locator('[data-filter-value-trigger="tag"]')).toHaveText('support', { timeout: UI_READY });
    // Beside the chip: the panel starts at the chip's bottom edge. Anchored to the Filter button it would start
    // at the toolbar, above the chip strip.
    // Polled: the popover settles its position after it opens.
    await expect.poll(async () => {
      const chipBox = await tagChip.boundingBox();
      const panelBox = await panel.boundingBox();
      return chipBox && panelBox ? panelBox.y - (chipBox.y + chipBox.height) : Number.NEGATIVE_INFINITY;
    }, { timeout: UI_READY }).toBeGreaterThanOrEqual(-1);
    await panel.getByRole('button', { name: 'Add filter', exact: true }).click();
    await panel.getByRole('button', { name: 'Property', exact: true }).click();
    // The Tag row holds its rowGroup, so the new row's picker offers Label alone.
    await expect(page.locator('[data-filter-property-option]')).toHaveCount(1, { timeout: UI_READY });
    await page.locator('[data-filter-property-option="label"]').click();
    await page.locator('[data-filter-value-trigger="label"]').click();
    const responsePromise = listResponse(query => query.get('tag') === 'support' && query.get('label') === 'production');
    await page.locator('[data-filter-value-option="production"]').click();
    const body = await read(await responsePromise);
    expect(ids(body)).toEqual([a.id]);
    expect(body.count).toBe(1);
    await closePanel();
    await expect(listed).toHaveText([names.a], { timeout: UI_READY });
    await expect(chips).toHaveCount(2, { timeout: UI_READY });
    await expect(labelChip).toHaveText(/^Label\s*=\s*production$/, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('Remove the Label chip with its ×', async () => {
    // The × returns the filters to the Tag-only query, which the list cache can answer, so the rows are polled
    // rather than a request awaited.
    await labelChip.locator('.MuiChip-deleteIcon').click();
    await expect(labelChip).toHaveCount(0, { timeout: UI_READY });
    await expect(tagChip).toHaveCount(1, { timeout: UI_READY });
    await expect.poll(rowNames, { timeout: UI_READY }).toEqual(sorted([names.a, names.c]));
  }, { timeout: UI_READY });

  await test.step(`Search ${TOKEN} with the tag still set`, async () => {
    // B's name holds the word too; only the tag leaves it out.
    const responsePromise = listResponse(query => query.get('search') === TOKEN && query.get('tag') === 'support' && !query.get('label'));
    await search.fill(TOKEN);
    const body = await read(await responsePromise);
    expect(ids(body)).toEqual([c.id]);
    await expect(listed).toHaveText([names.c], { timeout: UI_READY });
    await expect(tagChip).toHaveCount(1, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('Clear the chips and keep the search text', async () => {
    // Clear empties the tag and the label; axios may send them as empty values, so they are read as text.
    const responsePromise = listResponse(query => query.get('search') === TOKEN && !query.get('tag') && !query.get('label'));
    await page.locator('[data-filter-chips-action="clear"]').click();
    const response = await responsePromise;
    const query = sent(response);
    expect([query.get('search'), query.get('tag') ?? '', query.get('label') ?? '', query.get('sort'), query.get('order')])
      .toEqual([TOKEN, '', '', 'updated', 'desc']);
    // Newest first: C was created after every write to B.
    expect(ids(await read(response))).toEqual([c.id, b.id]);
    await expect(search).toHaveValue(TOKEN, { timeout: UI_READY });
    await expect(chips).toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByRole('button', { name: 'Filter', exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(listed).toHaveText([names.c, names.b], { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('Sort by the Name header', async () => {
    const nameHeader = page.getByRole('columnheader', { name: 'Name', exact: true });
    // The controller starts on sort=updated, so the Updated header holds the sort until Name is clicked.
    await expect(page.getByRole('columnheader', { name: 'Updated', exact: true })).toHaveAttribute('aria-sort', 'descending', { timeout: UI_READY });
    const responsePromise = listResponse(query => query.get('search') === TOKEN && query.get('sort') === 'name');
    await nameHeader.getByRole('button').click();
    const response = await responsePromise;
    const query = sent(response);
    expect([query.get('sort'), query.get('order'), query.get('tag') ?? '', query.get('label') ?? '']).toEqual(['name', 'asc', '', '']);
    const body = await read(response);
    expect(ids(body)).toEqual([b.id, c.id]);
    expect(body.results.map(item => item.name)).toEqual([names.b, names.c]);
    await expect(listed).toHaveText([names.b, names.c], { timeout: UI_READY });
    await expect(nameHeader).toHaveAttribute('aria-sort', 'ascending', { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('The list API returns the same ids for the same params', async () => {
    const observed: Record<string, string[]> = {};
    const check = async (key: string, params: Record<string, string>, expected: string[], ordered = false) => {
      const found = await list(params);
      observed[key] = ids(found);
      expect(ordered ? ids(found) : sorted(ids(found)), key).toEqual(ordered ? expected : sorted(expected));
      expect(found.count, key).toBe(expected.length);
    };
    await check('tag', { tag: 'support' }, [a.id, c.id]);
    await check('tag+label', { tag: 'support', label: 'production' }, [a.id]);
    await check('search+tag', { search: TOKEN, tag: 'support' }, [c.id]);
    await check('search', { search: TOKEN }, [c.id, b.id], true);
    await check('search+name', { search: TOKEN, sort: 'name', order: 'asc' }, [b.id, c.id], true);
    // Not on the UI path: staging is B's alone.
    await check('label-staging', { label: 'staging' }, [b.id]);
    await testInfo.attach('contexts-library-api-results', { contentType: 'application/json', body: JSON.stringify(observed) });
  }, { timeout: UI_READY });
});
