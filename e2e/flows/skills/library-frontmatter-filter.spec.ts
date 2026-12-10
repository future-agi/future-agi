import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/routes/paths.js:skills; model_hub/urls_skills_hub.py:skills-list (SkillListView)
// and skills-search (SkillSearchView), which the library page reads through.
const LIBRARY = '/dashboard/skills';
const SKILLS = '/model-hub/skills/';
const SEARCH = `${SKILLS}search/`;
// README first-paint budget, not CDC: every write below is acknowledged before it is read.
const UI_READY = 60_000;
// serializers/skills_hub.py:SkillLibraryQuery; the nested key form is documented there (metadata.owner).
const KEY = 'metadata.owner';
// selectors/skills_hub.py:_FRONTMATTER_TERM; a search term matches with contains, ignoring case.
const SEARCH_TERM = 'frontmatter.metadata.owner:support';

type Envelope<T> = { status: boolean; result: T };
type Library = { count: number; results: { id: string; name: string }[]; stats: { total: number } };
type Published = { skill: { id: string }; version: { number: number } };

const ids = (library: Library) => library.results.map(skill => skill.id).sort();

test('SKILLS-E2E-004: a developer finds skills by a SKILL.md frontmatter value in the library', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-004', area: 'skills',
    userGoal: 'A developer narrows the Skills library to the skills whose SKILL.md frontmatter has a given value, with the frontmatter filter or a frontmatter search term',
    steps: [
      'publish two skills whose SKILL.md metadata.owner is payments and support',
      'open the Skills library and see both skills',
      'open Filter, choose the property Owner (metadata.owner), leave the operator on equals, type payments, and see only the payments skill',
      'delete the Owner chip with its × and see both skills listed again',
      'search for frontmatter.metadata.owner:support and see only the support skill',
    ],
    backendChecks: [
      'both skills are published in the actor workspace, and the unfiltered library list returns exactly both ids',
      'the UI sends frontmatter_key=metadata.owner, frontmatter_op=equals and frontmatter_value=payments, and the list response holds only the payments skill id',
      'the UI sends the frontmatter search term with no frontmatter_key, and the list response holds only the support skill id',
      'the library list API called directly with the same frontmatter params, and with the same search term, returns the same single ids',
    ],
  }),
}, async ({ browser, scopeActors }, testInfo) => {
  test.setTimeout(420_000); // 6 stages × 60s (1 seed, 4 UI, 1 API) + provisioning/cleanup 60s.
  // OwnerB has one empty default workspace (see SKILLS-E2E-001), so the two
  // skills below are the whole library and an exact id set is meaningful.
  const actor = scopeActors.ownerB;
  const prefix = `e2e-skills4-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const paymentsName = `${prefix}-payments`;
  const supportName = `${prefix}-support`;
  const read = async <T>(path: string, params?: Record<string, string | number>): Promise<T> => {
    const body = await actor.api.get<Envelope<T>>(path, params);
    expect(body.status).toBe(true);
    return body.result;
  };
  // checks.py: metadata must be a string-to-string map.
  const skillMd = (name: string, owner: string) =>
    `---\nname: ${name}\ndescription: Use when a synthetic ${owner} request needs the frontmatter filter flow.\n` +
    `metadata:\n  owner: ${owner}\n---\n# Synthetic ${owner} skill\nSynthetic fixture only; do not execute.\n`;
  // The list call the library makes (src/api/skills/endpoints.js:search), not the runtime or detail reads:
  // a POST with every search and filter field in its JSON body.
  const isList = (response: Response) => {
    const url = new URL(response.url());
    return url.pathname.endsWith(SEARCH) && response.request().method() === 'POST';
  };
  const sentBody = (response: Response) =>
    (response.request().postDataJSON() ?? {}) as Record<string, unknown>;
  let paymentsId = '';
  let supportId = '';

  const context = await scopeActors.openContext(browser, actor);
  const page = await context.newPage();
  await page.setViewportSize({ width: 1440, height: 900 });
  page.setDefaultTimeout(UI_READY);
  // Desktop DataTable: one name link per row, as SKILLS-E2E-001 reads it.
  const listed = page.getByRole('cell').getByRole('link');
  // Typed text never reaches the page URL, in any encoding.
  const expectNotInPageUrl = (text: string) => {
    expect(new URL(page.url()).searchParams.has('search')).toBe(false);
    expect(decodeURIComponent(page.url())).not.toContain(text);
  };

  try {
    await test.step('Publish two skills that differ only in metadata.owner', async () => {
      const initial = await read<Library>(SKILLS);
      expect(initial.results).toEqual([]);
      // PushRequest (SKILLS-E2E-001 long-file fixture): a new identity publishes at release revision 0.
      const publish = (name: string, owner: string) => actor.api.post<Envelope<Published>>(`${SKILLS}publish/`, {
        files: [{ path: 'SKILL.md', content: skillMd(name, owner) }], labels: ['production'],
        acknowledge_warnings: true, expected_release_revision: 0,
      });
      const payments = await publish(paymentsName, 'payments');
      const support = await publish(supportName, 'support');
      paymentsId = payments.result.skill.id;
      supportId = support.result.skill.id;
      expect(payments.result.version.number).toBe(1);
      expect(support.result.version.number).toBe(1);
      await testInfo.attach('frontmatter-fixtures', { contentType: 'application/json', body: JSON.stringify({
        paymentsId, paymentsName, supportId, supportName, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      }) });
      expect(ids(await read<Library>(SKILLS))).toEqual([paymentsId, supportId].sort());
    }, { timeout: UI_READY });

    await test.step('Open the library and see both skills', async () => {
      await page.goto(LIBRARY, { waitUntil: 'domcontentloaded' });
      await expect(page.getByRole('heading', { name: 'Skills', exact: true })).toBeVisible({ timeout: UI_READY });
      await expect.poll(async () => (await listed.allTextContents()).sort(), { timeout: UI_READY })
        .toEqual([paymentsName, supportName].sort());
    }, { timeout: UI_READY });

    // libraryFilters.js gives each frontmatter key a Filter panel property with the id "fm:<key>",
    // and the chip that FilterChips (shared with Tracing) draws for it carries that id as its column.
    const ownerChip = page.locator(`[data-filter-chip-column="fm:${KEY}"]`);

    await test.step('Filter by metadata.owner equals payments', async () => {
      // With no filter set the trigger is named "Filter" alone; a count joins the name once one is.
      await page.getByRole('button', { name: 'Filter', exact: true }).click();
      // The panel opens on one empty row whose property picker is a "Property" button (FilterPanel.test.jsx).
      await page.getByRole('button', { name: 'Property', exact: true }).click();
      await page.locator(`[data-filter-property-option="fm:${KEY}"]`).click();
      // A text property starts on the operator shown as "equals", sent as frontmatter_op=equals.
      // Show reads "All skills" and the agent picker holds no text, so only the row's operator matches.
      await expect(page.getByRole('combobox').filter({ hasText: /^equals$/ })).toBeVisible({ timeout: UI_READY });
      // Until the row has a value the library sends no frontmatter params, so typing the value is what fetches.
      const responsePromise = page.waitForResponse(response => isList(response) &&
        sentBody(response).frontmatter_value === 'payments', { timeout: UI_READY });
      await page.getByPlaceholder('Enter text...').fill('payments');
      const response = await responsePromise;
      expect(response.status()).toBe(200);
      expect(new URL(response.url()).search).toBe('');
      const sent = sentBody(response);
      expect([sent.frontmatter_key, sent.frontmatter_op, sent.frontmatter_value])
        .toEqual([KEY, 'equals', 'payments']);
      const body = (await response.json()) as Envelope<Library>;
      expect(ids(body.result)).toEqual([paymentsId]);
      // Escape shuts the panel and leaves its row applied; once the panel's value box is gone the
      // table and the chips row are in view again.
      await page.keyboard.press('Escape');
      await expect(page.getByPlaceholder('Enter text...')).toBeHidden({ timeout: UI_READY });
      // The trigger, now named with its filter count, reports the panel as closed.
      await expect(page.getByRole('button', { name: /^Filter/ })).toHaveAttribute('aria-expanded', 'false');
      await expect(listed).toHaveText([paymentsName], { timeout: UI_READY });
      await expect(ownerChip).toHaveCount(1);
      await expect(ownerChip).toContainText('Owner');
      await expect(ownerChip).toContainText('payments');
    }, { timeout: UI_READY });

    await test.step('Clear the frontmatter filter from its chip', async () => {
      // Search and the frontmatter filter combine, so the filter must be gone before the search term.
      // The × drops the whole frontmatter_* triple from the page URL. The unfiltered answer can come
      // from the query cache, so the rows are polled rather than a request awaited.
      await ownerChip.locator('.MuiChip-deleteIcon').click();
      await expect(ownerChip).toHaveCount(0);
      await expect.poll(() => [...new URL(page.url()).searchParams.keys()].filter(name => name.startsWith('frontmatter_')),
        { timeout: UI_READY }).toEqual([]);
      await expect.poll(async () => (await listed.allTextContents()).sort(), { timeout: UI_READY })
        .toEqual([paymentsName, supportName].sort());
    }, { timeout: UI_READY });

    await test.step('Search frontmatter.metadata.owner:support', async () => {
      const responsePromise = page.waitForResponse(response => {
        if (!isList(response)) return false;
        const sent = sentBody(response);
        return sent.search === SEARCH_TERM && !('frontmatter_key' in sent);
      }, { timeout: UI_READY });
      await page.getByRole('textbox', { name: 'Search skills', exact: true }).fill(SEARCH_TERM);
      const response = await responsePromise;
      expect(response.status()).toBe(200);
      // The typed text went in the request body only: not the request URL, not the page URL.
      expect(new URL(response.url()).search).toBe('');
      expectNotInPageUrl(SEARCH_TERM);
      const body = (await response.json()) as Envelope<Library>;
      expect(ids(body.result)).toEqual([supportId]);
      await expect(listed).toHaveText([supportName], { timeout: UI_READY });
      expectNotInPageUrl(SEARCH_TERM);
    }, { timeout: UI_READY });

    await test.step('The library list API returns the same ids for the same params', async () => {
      const filtered = await read<Library>(SKILLS, { frontmatter_key: KEY, frontmatter_op: 'equals', frontmatter_value: 'payments' });
      expect(ids(filtered)).toEqual([paymentsId]);
      expect(filtered.count).toBe(1);
      const searched = await read<Library>(SKILLS, { search: SEARCH_TERM });
      expect(ids(searched)).toEqual([supportId]);
      expect(searched.count).toBe(1);
      await testInfo.attach('frontmatter-api-results', { contentType: 'application/json', body: JSON.stringify({
        filtered: ids(filtered), searched: ids(searched),
      }) });
    }, { timeout: UI_READY });
  } finally {
    if (testInfo.status !== testInfo.expectedStatus) {
      await testInfo.attach('skills-failure', { body: await page.screenshot({ animations: 'disabled' }), contentType: 'image/png' });
    }
    await context.close();
  }
});
