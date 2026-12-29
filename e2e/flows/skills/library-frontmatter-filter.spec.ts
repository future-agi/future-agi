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
      // The toolbar holds only the search box and Filter, so the row's operator is the one combobox reading equals.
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

// serializers/skills_hub.py:SkillLibraryQuery.content_search; selectors/skills_library_content.py.
// Literal text of 3–128 characters, matched ignoring case in each latest version's files.
const PHRASE = 'quarterly ledger reconciliation window';
// Only the second version of one skill holds this phrase.
const UNIQUE_PHRASE = 'escalate to the regional ledger desk';
// Near miss: PHRASE with its last word changed, so it is in no file.
const ABSENT_PHRASE = 'quarterly ledger reconciliation door';
// serializers/skills_hub.py:ContentMatch.snippet max_length (limits.MAX_CONTENT_SNIPPET).
const MAX_SNIPPET = 160;
const NOTES = 'references/notes.md';
// Both sides of a phrase outrun the snippet window, so a hit is cut with an ellipsis at each end.
const FILLER = 'Synthetic reference text for the library search flow only; it holds nothing to run. '.repeat(3);

type ContentMatch = { path: string; version: number; snippet: string };
type SearchPage = {
  count: number; page: number; page_size: number; total_pages: number; stats: { total: number };
  results: { id: string; name: string; content_matches?: ContentMatch[] }[];
  content_search_incomplete?: boolean; content_search_withheld?: number;
};

test('SKILLS-E2E-005: a developer finds skills by a frontmatter prefix or suffix and by text in their other files', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-005', area: 'skills',
    userGoal: 'A developer narrows the Skills library from the Filter panel by a SKILL.md frontmatter prefix or suffix, and through the library API finds skills by text that is only in their other files, with the file, version and an excerpt for each hit',
    steps: [
      'publish four skills whose SKILL.md metadata.owner is alpha-core, alpha-edge, beta-core and core-alpha, each with a reference file, the first three holding a shared phrase',
      'publish a second version of the beta-core skill whose reference file adds a phrase no other file holds',
      'open the Skills library and see all four skills',
      'open Filter, choose Owner (metadata.owner), pick starts with, type alpha, and see the alpha-core and alpha-edge skills',
      'switch the operator to ends with, type core, and see the alpha-core and beta-core skills',
      'list the library with metadata.owner starts_with alpha, then with ends_with core',
      'search file text for the phrase only the second version holds',
      'search file text for the shared phrase, sorted by name, two skills per page, and read both pages',
      'search file text for a phrase no file holds',
    ],
    backendChecks: [
      'the actor workspace library is empty before publishing, then holds exactly the four skill ids, with the beta-core skill at version 2',
      'the UI sends frontmatter_key=metadata.owner with frontmatter_op starts_with/alpha and ends_with/core, and each list response holds exactly those ids',
      'starts_with alpha returns exactly the alpha-core and alpha-edge ids and ends_with core exactly the alpha-core and beta-core ids, each with count 2',
      'the phrase only in the second version returns only the beta-core id with count 1 and one match at references/notes.md, version 2, with an excerpt of at most 160 characters cut from that file around the phrase',
      'the shared phrase returns count 3 and total_pages 2 on both pages, the first two ids by name on page 1 and the third on page 2, each with one match at references/notes.md, its latest version and an excerpt',
      'every file-text search reports content_search_incomplete false and content_search_withheld 0, and the absent phrase returns no ids with count 0',
    ],
  }),
}, async ({ browser, scopeActors }, testInfo) => {
  test.setTimeout(540_000); // 8 stages × 60s (1 seed, 3 UI, 4 API) + provisioning/cleanup 60s.
  // OwnerB has one empty default workspace (see SKILLS-E2E-001), so the four
  // skills below are the whole library and exact id sets and counts are meaningful.
  const actor = scopeActors.ownerB;
  const prefix = `e2e-skills5-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const owners = ['alpha-core', 'alpha-edge', 'beta-core', 'core-alpha'];
  // Name order is owner order, so a page sorted by name is known in advance.
  const names = owners.map((_, index) => `${prefix}-${'abcd'[index]}`);
  const read = async <T>(path: string, params?: Record<string, string | number>): Promise<T> => {
    const body = await actor.api.get<Envelope<T>>(path, params);
    expect(body.status).toBe(true);
    return body.result;
  };
  // checks.py: metadata must be a string-to-string map. No phrase above is in any SKILL.md.
  const skillMd = (name: string, owner: string) =>
    `---\nname: ${name}\ndescription: Use when a synthetic ${owner} request needs the library search flow.\n` +
    `metadata:\n  owner: ${owner}\n---\n# Synthetic ${owner} skill\nSynthetic fixture only; do not execute.\n`;
  // checks.py:safe_search_text searches a plain Markdown file whole; nothing here reads as a credential.
  const notes = (owner: string, ...phrases: string[]) =>
    `# Synthetic ${owner} reference\n${FILLER}\n${phrases.map(phrase => `${phrase}.\n${FILLER}\n`).join('')}`;
  const skillIds: string[] = [];
  // The reference file text of each skill's latest version, by skill id.
  const latestNotes = new Map<string, string>();
  // selectors/skills_library_content.py:_first_hit: one match, from the first file holding the phrase.
  const expectHit = (row: SearchPage['results'][number], version: number, phrase: string) => {
    const matches = row.content_matches ?? [];
    expect(matches.map(match => [match.path, match.version])).toEqual([[NOTES, version]]);
    const snippet = matches[0].snippet;
    expect(snippet.length).toBeLessThanOrEqual(MAX_SNIPPET);
    expect(snippet).toContain(phrase);
    expect([snippet.startsWith('…'), snippet.endsWith('…')]).toEqual([true, true]);
    expect(latestNotes.get(row.id)).toContain(snippet.slice(1, -1));
  };
  // A release left out of file-text search would also look like a miss.
  const expectComplete = (found: SearchPage) =>
    expect([found.content_search_incomplete, found.content_search_withheld]).toEqual([false, 0]);
  const observed: Record<string, string[][]> = {};
  // The library's list call (src/api/skills/endpoints.js:search) with one metadata.owner match.
  const isOwnerList = (response: Response, op: string, value: string) => {
    const url = new URL(response.url());
    if (!url.pathname.endsWith(SEARCH) || response.request().method() !== 'POST') return false;
    const sent = (response.request().postDataJSON() ?? {}) as Record<string, unknown>;
    return sent.frontmatter_key === KEY && sent.frontmatter_op === op && sent.frontmatter_value === value;
  };

  const context = await scopeActors.openContext(browser, actor);
  const page = await context.newPage();
  await page.setViewportSize({ width: 1440, height: 900 });
  page.setDefaultTimeout(UI_READY);
  // Desktop DataTable: one name link per row, as SKILLS-E2E-001 reads it.
  const listed = page.getByRole('cell').getByRole('link');
  // The chip FilterChips draws for a frontmatter row carries its "fm:<key>" panel id as its column.
  const ownerChip = page.locator(`[data-filter-chip-column="fm:${KEY}"]`);
  // An open Filter panel hides the page behind it, so the rows are read once it closes.
  const closePanel = async () => {
    await page.keyboard.press('Escape');
    await expect(page.getByPlaceholder('Enter text...')).toBeHidden({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: /^Filter/ })).toHaveAttribute('aria-expanded', 'false');
  };

  try {
    await test.step('Publish four skills and a second version of the beta-core skill', async () => {
      const initial = await read<Library>(SKILLS);
      expect(initial.results).toEqual([]);
      for (const [index, owner] of owners.entries()) {
        const content = notes(owner, ...(owner === 'core-alpha' ? [] : [PHRASE]));
        // PushRequest (SKILLS-E2E-001 long-file fixture): a new identity publishes at release revision 0.
        const published = await actor.api.post<Envelope<Published>>(`${SKILLS}publish/`, {
          files: [{ path: 'SKILL.md', content: skillMd(names[index], owner) }, { path: NOTES, content }],
          labels: ['production'], acknowledge_warnings: true, expected_release_revision: 0,
        });
        expect(published.result.version.number).toBe(1);
        skillIds.push(published.result.skill.id);
        latestNotes.set(published.result.skill.id, content);
      }
      // PushRequest by SKILL.md name publishes onto the existing skill. It moves no
      // label, so governance.py:authorize_release_locked needs no release revision.
      const betaNotes = notes('beta-core', PHRASE, UNIQUE_PHRASE);
      const second = await actor.api.post<Envelope<Published>>(`${SKILLS}publish/`, {
        files: [{ path: 'SKILL.md', content: skillMd(names[2], 'beta-core') }, { path: NOTES, content: betaNotes }],
        acknowledge_warnings: true,
      });
      expect([second.result.skill.id, second.result.version.number]).toEqual([skillIds[2], 2]);
      latestNotes.set(skillIds[2], betaNotes);
      await testInfo.attach('library-search-fixtures', { contentType: 'application/json', body: JSON.stringify({
        skillIds, names, owners, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      }) });
      expect(ids(await read<Library>(SKILLS))).toEqual([...skillIds].sort());
    }, { timeout: UI_READY });

    // First paint gets a step of its own, as in SKILLS-E2E-004, so a slow cold load and the
    // filter round trip never share one step's budget.
    await test.step('Open the library and see all four skills', async () => {
      await page.goto(LIBRARY, { waitUntil: 'domcontentloaded' });
      await expect(page.getByRole('heading', { name: 'Skills', exact: true })).toBeVisible({ timeout: UI_READY });
      await expect.poll(async () => (await listed.allTextContents()).sort(), { timeout: UI_READY })
        .toEqual([...names].sort());
    }, { timeout: UI_READY });

    await test.step('Filter the library by metadata.owner starts with alpha', async () => {
      await page.getByRole('button', { name: 'Filter', exact: true }).click();
      await page.getByRole('button', { name: 'Property', exact: true }).click();
      await page.locator(`[data-filter-property-option="fm:${KEY}"]`).click();
      // The toolbar holds only the search box and Filter, so the row's operator is the one combobox reading equals.
      await page.getByRole('combobox').filter({ hasText: /^equals$/ }).click();
      await page.getByRole('option', { name: 'starts with', exact: true }).click();
      // Until the row has a value the library sends no frontmatter params, so typing the value is what fetches.
      const responsePromise = page.waitForResponse(response => isOwnerList(response, 'starts_with', 'alpha'), { timeout: UI_READY });
      await page.getByPlaceholder('Enter text...').fill('alpha');
      const response = await responsePromise;
      expect(response.status()).toBe(200);
      const body = (await response.json()) as Envelope<Library>;
      expect(ids(body.result)).toEqual([skillIds[0], skillIds[1]].sort());
      observed.uiPrefixed = [ids(body.result)];
      await closePanel();
      // Names sort in owner order, so the two alpha skills are the first two names.
      await expect.poll(async () => (await listed.allTextContents()).sort(), { timeout: UI_READY })
        .toEqual([names[0], names[1]]);
    }, { timeout: UI_READY });

    await test.step('Switch the operator to ends with core', async () => {
      // The panel reopens on the row it applied.
      await page.getByRole('button', { name: /^Filter/ }).click();
      await page.getByRole('combobox').filter({ hasText: /^starts with$/ }).click();
      await page.getByRole('option', { name: 'ends with', exact: true }).click();
      // Switching the operator can apply "ends with alpha" first; only the value core is waited for.
      const responsePromise = page.waitForResponse(response => isOwnerList(response, 'ends_with', 'core'), { timeout: UI_READY });
      await page.getByPlaceholder('Enter text...').fill('core');
      const response = await responsePromise;
      expect(response.status()).toBe(200);
      const body = (await response.json()) as Envelope<Library>;
      expect(ids(body.result)).toEqual([skillIds[0], skillIds[2]].sort());
      observed.uiSuffixed = [ids(body.result)];
      await closePanel();
      await expect.poll(async () => (await listed.allTextContents()).sort(), { timeout: UI_READY })
        .toEqual([names[0], names[2]]);
      await expect(ownerChip).toHaveCount(1);
      await expect(ownerChip).toContainText('ends with');
      await expect(ownerChip).toContainText('core');
    }, { timeout: UI_READY });

    await test.step('List the library by metadata.owner starts_with alpha, then ends_with core', async () => {
      // selectors/skills_hub.py:_frontmatter_q. A contains match would also return core-alpha.
      const prefixed = await read<SearchPage>(SKILLS, { frontmatter_key: KEY, frontmatter_op: 'starts_with', frontmatter_value: 'alpha' });
      expect(ids(prefixed)).toEqual([skillIds[0], skillIds[1]].sort());
      expect(prefixed.count).toBe(2);
      const suffixed = await read<SearchPage>(SKILLS, { frontmatter_key: KEY, frontmatter_op: 'ends_with', frontmatter_value: 'core' });
      expect(ids(suffixed)).toEqual([skillIds[0], skillIds[2]].sort());
      expect(suffixed.count).toBe(2);
      observed.prefixed = [ids(prefixed)];
      observed.suffixed = [ids(suffixed)];
    }, { timeout: UI_READY });

    // No build used for these flows sets VITE_SKILL_CONTENT_SEARCH, so the Filter panel has no
    // File text row here and file text is searched through the library API.
    await test.step('Search file text for the phrase only the second version holds', async () => {
      const found = await read<SearchPage>(SKILLS, { content_search: UNIQUE_PHRASE });
      expect(ids(found)).toEqual([skillIds[2]]);
      expect(found.count).toBe(1);
      expectComplete(found);
      expectHit(found.results[0], 2, UNIQUE_PHRASE);
      observed.unique = [ids(found)];
    }, { timeout: UI_READY });

    await test.step('Search file text for the shared phrase two skills per page', async () => {
      const pages: SearchPage[] = [];
      for (const pageNumber of [1, 2]) {
        pages.push(await read<SearchPage>(SKILLS, { content_search: PHRASE, sort: 'name', order: 'asc', page: pageNumber, page_size: 2 }));
      }
      expect(pages.map(found => [found.count, found.page, found.page_size, found.total_pages]))
        .toEqual([[3, 1, 2, 2], [3, 2, 2, 2]]);
      expect(pages.map(found => found.results.map(row => row.id))).toEqual([[skillIds[0], skillIds[1]], [skillIds[2]]]);
      pages.forEach(expectComplete);
      // Only the beta-core skill has a second version; the others match at version 1.
      pages.flatMap(found => found.results).forEach((row, index) => expectHit(row, index === 2 ? 2 : 1, PHRASE));
      observed.shared = pages.map(found => found.results.map(row => row.id));
    }, { timeout: UI_READY });

    await test.step('Search file text for a phrase no file holds', async () => {
      const none = await read<SearchPage>(SKILLS, { content_search: ABSENT_PHRASE });
      expect([none.results, none.count, none.total_pages]).toEqual([[], 0, 0]);
      expectComplete(none);
      observed.absent = [ids(none)];
      await testInfo.attach('library-search-api-results', { contentType: 'application/json', body: JSON.stringify(observed) });
    }, { timeout: UI_READY });
  } finally {
    if (testInfo.status !== testInfo.expectedStatus) {
      await testInfo.attach('skills-failure', { body: await page.screenshot({ animations: 'disabled' }), contentType: 'image/png' });
    }
    await context.close();
  }
});
