import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { mcpSession } from '../../lib/mcp-client';

// frontend/src/routes/paths.js:skills, the sidebar Skills link (layouts/dashboard/config-navigation.jsx).
const LIBRARY_URL = /\/dashboard\/skills(?:\?.*)?$/;
// model_hub/urls_skills_hub.py: publish/, <id>/ (SkillDetailView).
const SKILLS = '/model-hub/skills/';
// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
// VersionsTab.jsx Labels section: one "<labelDisplayName(name)> → v<version>" line per label.
// Any label name (limits.py LABEL_RE, first character capitalised by terms.js), so a stray label is counted.
const LABEL_LINE = /^[A-Z0-9][a-z0-9-]* → v\d+$/;
// VersionsTab.jsx "Skill versions" table, Labels column: one StatusBadge per label, labelTitle(name).
const LABEL_BADGE = /^[A-Z0-9][a-z0-9-]*$/;
// LabelHistoryDrawer.jsx: one "<label>: <vN | Not set> → <vN | Removed>" line per event, newest first.
const HISTORY_LINE = /^[a-z0-9-]+: (?:Not set|v\d+) → (?:Removed|v\d+)$/;

type Envelope<T> = { status: boolean; result: T };
type Pointer = { name: string; version: number };
// serializers/skills_hub.py:PushResult.
type Pushed = { release_revision: number; skill: { id: string }; version: { id: string; number: number; digest: string } };
// serializers/skills_hub.py:SkillDetail (SkillSummary release_revision and labels).
type Detail = { release_revision: number; labels: Pointer[] };
// serializers/skills_hub.py:SkillPage, the list_skills payload (tools.yaml unwraps result).
type Library = { results: { id: string; release_revision: number; labels: Pointer[] }[] };
// serializers/skills_hub.py:VersionLabelSetResult, the replace_skill_version_labels payload.
type LabelSet = {
  version: { id: string; number: number; digest: string }; labels: string[]; added: string[];
  moved: { label: string; from_version: number }[]; removed: string[]; unchanged: string[];
  release_revision: number; changed: boolean;
};
// mcp_app.py passes the server error body through as details: SkillsHubError code and detail.
type ServerError = { code?: string; detail?: unknown };
type EventRow = { label: string; from_version: number | null; to_version: number | null; release_revision: number };

const pointers = (labels: Pointer[]) => labels.map(label => `${label.name}@v${label.version}`).sort();

// VersionsTab.jsx: a version row is the one whose RowActions button is "Actions for v<n>".
const versionBadges = (page: Page, number: number) => page
  .getByRole('table', { name: 'Skill versions', exact: true })
  .getByRole('row')
  .filter({ has: page.getByRole('button', { name: `Actions for v${number}`, exact: true }) })
  .locator('td[data-column="labels"]')
  .getByText(LABEL_BADGE);

test('SKILLS-E2E-141: an MCP client sets the exact labels of one skill version and the Versions tab shows the change', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-141', area: 'skills',
    userGoal: 'A developer\'s MCP client makes the labels on one skill version exactly the list it sends, in one call that names the release revision it read; the Versions tab and its label history show the moved, added and removed labels, and stale or protected changes are refused without writing anything',
    steps: [
      'publish v1 with production and staging, then v2 with canary, through the API with expected_release_revision',
      'sign in through the login page, click Skills, search the library for the skill and open it',
      'click the Versions tab and read the labels and the v1 and v2 rows',
      'open an MCP session with the org key pair, read release_revision with list_skills and call replace_skill_version_labels on v2 with staging and qa',
      'read the staging release verdict and check the rollback target against the move',
      'reload, click Versions and read the labels and the v1 and v2 rows',
      'open History for staging, then Label settings, History, and filter it to canary',
      'call replace_skill_version_labels with the stale revision, then with production on v2 at the current revision',
      'reload, click Versions and read the labels and the v1 and v2 rows again',
    ],
    backendChecks: [
      'list_skills returns the skill with the seeded labels and the release_revision GET /model-hub/skills/{id}/ reports',
      'replace_skill_version_labels answers v2 with labels qa and staging: added qa, moved staging from v1, removed canary, nothing unchanged, changed, release_revision three higher',
      'GET /model-hub/skills/{id}/ then has production on v1, qa and staging on v2, no canary, at the answered release_revision',
      'PG model_hub_hubskilllabelevent gains exactly three rows for the call, one release revision each: canary v2 to none, qa none to v2, staging v1 to v2',
      'the stale call answers HTTP_409 release_conflict with the current release_revision; production on v2 answers HTTP_403 protected_labels_not_settable naming production',
      'after both refused calls the label events, the labels and release_revision are unchanged',
    ],
    browserChecks: [
      'the Labels section and the v1 and v2 rows show canary on v2 with production and staging on v1, then production on v1 with qa and staging on v2, and the same after the refused calls',
      'History for staging lists v1 → v2 then Not set → v1; history filtered to canary lists v2 → Removed then Not set → v2',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 8 browser steps x UI_READY (480 s) + publishes, MCP calls and PG reads (60 s): 540 s.
  test.setTimeout(540_000);
  const name = `e2e-skills141-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  // PushRequest/FileInput: a push by the same name with other content publishes the next version.
  const files = (text: string) => [{ path: 'SKILL.md', content:
    `---\nname: ${name}\ndescription: Use when a synthetic request needs the version label replacement flow.\n---\n${text}\n` }];
  const detail = async (skillId: string) => (await actor.api.get<Envelope<Detail>>(`${SKILLS}${skillId}/`)).result;
  const events = (skillId: string) => probe.pg<EventRow>(
    `SELECT label, from_version, to_version, release_revision::int AS release_revision
       FROM model_hub_hubskilllabelevent WHERE skill_id = $1 ORDER BY release_revision`, [skillId]);

  const seeded = await test.step('seed v1 with production and staging, v2 with canary', async () => {
    const v1 = (await actor.api.post<Envelope<Pushed>>(`${SKILLS}publish/`, {
      files: files('Synthetic fixture v1; do not execute.'), labels: ['production', 'staging'],
      acknowledge_warnings: true, expected_release_revision: 0,
    })).result;
    const skillId = v1.skill.id;
    // A supplied expected_release_revision is checked even for unprotected labels.
    const afterV1 = await detail(skillId);
    const v2 = (await actor.api.post<Envelope<Pushed>>(`${SKILLS}publish/`, {
      files: files('Synthetic fixture v2; do not execute.'), labels: ['canary'],
      acknowledge_warnings: true, expected_release_revision: afterV1.release_revision,
    })).result;
    await testInfo.attach('replace-version-labels-seed', { contentType: 'application/json', body: JSON.stringify({
      skillId, name, v1: v1.version, v2: v2.version, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    }) });
    expect(v1.version.number).toBe(1);
    expect(v2.skill.id).toBe(skillId);
    expect(v2.version.number).toBe(2);
    const current = await detail(skillId);
    expect(pointers(current.labels)).toEqual(['canary@v2', 'production@v1', 'staging@v1']);
    const rows = await events(skillId);
    expect(rows.map(row => [row.label, row.from_version, row.to_version]))
      .toEqual([['production', null, 1], ['staging', null, 1], ['canary', null, 2]]);
    return { id: skillId, v2: v2.version, revision: current.release_revision, events: rows };
  });
  const id = seeded.id;

  // Bounds each click and fill as the other skills flows do; no action timeout is configured.
  page.setDefaultTimeout(UI_READY);
  await test.step('sign in through the login page', async () => {
    await signInThroughPage(page, actor);
  });

  await test.step('click Skills in the sidebar', async () => {
    const skillsLink = page.getByRole('navigation').getByRole('link', { name: 'Skills', exact: true });
    await expect(skillsLink).toBeVisible({ timeout: UI_READY });
    await skillsLink.click();
    await expect(page).toHaveURL(LIBRARY_URL, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('search the library for the skill and open it', async () => {
    // SkillsLibraryView.jsx: the "Search skills" field and one name link per row.
    await page.getByRole('textbox', { name: 'Search skills', exact: true }).fill(name);
    const listed = page.getByRole('cell').getByRole('link');
    await expect(listed).toHaveText([name], { timeout: UI_READY });
    await listed.click();
    await expect(page).toHaveURL(new RegExp(`/dashboard/skills/${id}(?:\\?.*)?$`), { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('click Versions: canary on v2, production and staging on v1', async () => {
    // SkillDetailView.jsx TAB_LABELS.versions.
    await page.getByRole('tab', { name: 'Versions', exact: true }).click();
    await expect(page.getByText(LABEL_LINE)).toHaveText(['Canary → v2', 'Production → v1', 'Staging → v1'], { timeout: UI_READY });
    await expect(versionBadges(page, 1)).toHaveText(['Production', 'Staging'], { timeout: UI_READY });
    await expect(versionBadges(page, 2)).toHaveText(['Canary'], { timeout: UI_READY });
  }, { timeout: UI_READY });

  const session = await test.step('open an MCP session for the same actor', () => mcpSession(E2E.apiUrl, actor));

  const revision = await test.step('list_skills reads the release revision', async () => {
    const library = await session.callTool<Library>('list_skills', { search: name });
    expect(library.results.map(skill => skill.id)).toEqual([id]);
    expect(pointers(library.results[0].labels)).toEqual(['canary@v2', 'production@v1', 'staging@v1']);
    expect(library.results[0].release_revision).toBe(seeded.revision);
    return library.results[0].release_revision;
  });

  const replaced = await test.step('replace_skill_version_labels on v2 moves staging, adds qa and removes canary', async () => {
    const result = await session.callTool<LabelSet>('replace_skill_version_labels', {
      skill_id: id, number: 2, labels: ['staging', 'qa'], expected_release_revision: revision,
    });
    await testInfo.attach('replace-result', { contentType: 'application/json', body: JSON.stringify(result) });
    expect(result.version).toEqual({ id: seeded.v2.id, number: 2, digest: seeded.v2.digest });
    expect(result.labels).toEqual(['qa', 'staging']);
    expect(result.added).toEqual(['qa']);
    expect(result.moved).toEqual([{ label: 'staging', from_version: 1 }]);
    expect(result.removed).toEqual(['canary']);
    expect(result.unchanged).toEqual([]);
    expect(result.changed).toBe(true);
    expect(result.release_revision).toBe(revision + 3);
    return result;
  });

  const afterReplace = await test.step('API and PG: the labels moved and each change wrote one event', async () => {
    const current = await detail(id);
    expect(current.release_revision).toBe(replaced.release_revision);
    expect(pointers(current.labels)).toEqual(['production@v1', 'qa@v2', 'staging@v2']);
    const rows = await events(id);
    await testInfo.attach('label-events', { contentType: 'application/json', body: JSON.stringify(rows) });
    expect(rows.slice(0, seeded.events.length)).toEqual(seeded.events);
    const added = rows.slice(seeded.events.length).sort((a, b) => a.label.localeCompare(b.label));
    expect(added.map(row => [row.label, row.from_version, row.to_version]))
      .toEqual([['canary', 2, null], ['qa', null, 2], ['staging', 1, 2]]);
    expect(added.map(row => row.release_revision).sort((a, b) => a - b))
      .toEqual([revision + 1, revision + 2, revision + 3]);
    return rows;
  });

  await test.step('MCP release verdict identifies the staging move and its rollback target', async () => {
    const card = await session.callTool<{
      comparison: { event_id: string }; rollback: { event_id: string };
    }>('get_skill_release_verdict', { resource_id: id, label: 'staging' });
    expect(card).toMatchObject({
      skill_id: id, label: 'staging', current_version: 2, release_revision: replaced.release_revision,
      candidate: { version: 2, digest: seeded.v2.digest },
      comparison: { from_version: 1, to_version: 2, event_id: expect.any(String) },
      rollback: { version: 1, event_id: card.comparison.event_id },
    });
  });

  await test.step('reload, click Versions: qa and staging on v2, production on v1, no canary', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('tab', { name: 'Versions', exact: true }).click();
    await expect(page.getByText(LABEL_LINE)).toHaveText(['Production → v1', 'Qa → v2', 'Staging → v2'], { timeout: UI_READY });
    await expect(versionBadges(page, 1)).toHaveText(['Production'], { timeout: UI_READY });
    await expect(versionBadges(page, 2)).toHaveText(['Qa', 'Staging'], { timeout: UI_READY });
  }, { timeout: UI_READY });

  // LabelHistoryDrawer.jsx: a dialog labelled by its "Label history" title.
  const history = page.getByRole('dialog', { name: 'Label history', exact: true });

  await test.step('History for staging: v1 → v2 is the newest change', async () => {
    // VersionsTab.jsx: each label line's RowActions ("Actions for <label>") holds Move and History.
    await page.getByRole('button', { name: 'Actions for staging', exact: true }).click();
    await page.getByRole('menuitem', { name: 'History', exact: true }).click();
    await expect(history.getByText(HISTORY_LINE)).toHaveText(['staging: v1 → v2', 'staging: Not set → v1'], { timeout: UI_READY });
    await history.getByRole('button', { name: 'Close label history', exact: true }).click();
    await expect(history).toBeHidden({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('History filtered to canary: v2 → Removed is the newest change', async () => {
    // canary has no label line now; VersionsTab.jsx "Label settings" opens History for all labels.
    await page.getByRole('button', { name: 'Label settings', exact: true }).click();
    await page.getByRole('menuitem', { name: 'History', exact: true }).click();
    // The Label filter offers the labels of the loaded events, so the unfiltered list comes first.
    await expect(history.getByText('canary: v2 → Removed', { exact: true })).toBeVisible({ timeout: UI_READY });
    await history.getByRole('combobox', { name: 'Label filter', exact: true }).click();
    await page.getByRole('option', { name: 'canary', exact: true }).click();
    await expect(history.getByText(HISTORY_LINE)).toHaveText(['canary: v2 → Removed', 'canary: Not set → v2'], { timeout: UI_READY });
    await history.getByRole('button', { name: 'Close label history', exact: true }).click();
    await expect(history).toBeHidden({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('the stale revision is refused with release_conflict', async () => {
    // Applied, this set would put canary back on v2 and drop qa and staging.
    const refused = await session.callToolError('replace_skill_version_labels', {
      skill_id: id, number: 2, labels: ['canary'], expected_release_revision: revision,
    });
    const server = refused.details as ServerError;
    expect(refused.code).toBe('HTTP_409');
    expect(server.code).toBe('release_conflict');
    expect(server.detail).toEqual({ release_revision: replaced.release_revision });
  });

  await test.step('production on v2 is refused with protected_labels_not_settable', async () => {
    const refused = await session.callToolError('replace_skill_version_labels', {
      skill_id: id, number: 2, labels: ['production'], expected_release_revision: replaced.release_revision,
    });
    const server = refused.details as ServerError;
    expect(refused.code).toBe('HTTP_403');
    expect(server.code).toBe('protected_labels_not_settable');
    expect(server.detail).toEqual({ protected_labels: ['production'], release_revision: replaced.release_revision });
  });

  await test.step('API and PG: the refused calls wrote nothing', async () => {
    expect(await events(id)).toEqual(afterReplace);
    const current = await detail(id);
    expect(current.release_revision).toBe(replaced.release_revision);
    expect(pointers(current.labels)).toEqual(['production@v1', 'qa@v2', 'staging@v2']);
  });

  await test.step('reload, click Versions: nothing changed', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('tab', { name: 'Versions', exact: true }).click();
    await expect(page.getByText(LABEL_LINE)).toHaveText(['Production → v1', 'Qa → v2', 'Staging → v2'], { timeout: UI_READY });
    await expect(versionBadges(page, 1)).toHaveText(['Production'], { timeout: UI_READY });
    await expect(versionBadges(page, 2)).toHaveText(['Qa', 'Staging'], { timeout: UI_READY });
  }, { timeout: UI_READY });
});
