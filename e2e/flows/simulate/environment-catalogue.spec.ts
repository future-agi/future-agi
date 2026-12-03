import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';

// Coverage this flow does not claim, and what covers it instead:
// - All 7 facet filter permutations, sort modes, URL param round-tripping, Public benchmarks
//   dialog, release-backed ReadyEnvironmentPanel drawer handoff, and ViewerLock UI gating:
//   frontend/src/sections/simulate/environments/catalogue/__tests__/EnvironmentCatalogueView.test.jsx
//   and catalogueParams.test.js.
// - SSRF-safe URL edge cases (IP literals, traversal, credentials, reserved paths, workspace caps),
//   system vs org release visibility, usage/interest ordering, and Viewer role refusals:
//   futureagi/simulate/tests/test_harness_catalogue.py and test_viewer_role_checks.py.
// - This E2E flow verifies the real UI -> Django API -> Postgres journey end-to-end with zero
//   assumptions about seeded system releases in the E2E database.

// One browser action's first-paint budget (see e2e/README.md "UI_READY").
const UI_READY = 60_000;

// Pinned from frontend/src/routes/paths.js and EnvironmentsHome.jsx.
const ENVIRONMENTS = '/dashboard/simulate/environments';

// Pinned from futureagi/simulate/views/harness_release.py and frontend/src/api/harness/releases.js.
const CATALOGUE_API = '/simulate/api/harness-releases/catalogue/';
const OPEN_ENVS_API = '/simulate/api/harness-releases/catalogue/open-environments/';
const INTEREST_API = '/simulate/api/harness-releases/catalogue/interest/';

// Pinned from EnvironmentCatalogueView.jsx, AddOpenEnvironmentDialog.jsx, catalogueParams.js,
// and futureagi/simulate/services/harness_catalogue.py.
const CATALOGUE_SUBTITLE =
  'Find every environment we can run, and see at a glance which ones run here.';
const INVALID_URL_ERROR =
  'Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.';
const EXTERNAL_SUPPORT_NOTE =
  "Added by link. We haven't read or tested an adapter for it yet, so it can't run here.";
const FILTER_LABELS = [
  'Agent type',
  'Task type',
  'Category',
  'Support',
  'Split',
  'Source',
  'Release',
  'Sort',
];

interface CatalogueEntryPayload {
  id: string;
  entry_key: string;
  name: string;
  source_kind: string;
  source_host: string;
  source_url: string | null;
  support_status: string;
  support_label: string;
  can_run: boolean;
  tasks_count: number | null;
  splits: string[];
  rl_access: string;
  rl_access_label: string;
  interest_count: number;
  user_requested: boolean;
}

interface CatalogueListPayload {
  results: CatalogueEntryPayload[];
  total: number;
  filtered_total: number;
}

interface AddOpenEnvPayload {
  entry: CatalogueEntryPayload;
  created: boolean;
}

interface InterestPayload {
  entry_key: string;
  requested: boolean;
  interest_count: number;
}

interface ErrorEnvelope {
  error?: string;
  message?: string;
}

test(
  'SIM-E2E-057: Browse the unified Environment Catalogue, filter via URL chips, add an Open Environment link, and record demand',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-057',
      area: 'simulate',
      userGoal:
        'A developer opens the unified Environment Catalogue from Build environment, refuses an unsupported URL, adds a GitHub environment link that renders honestly as Discovered · Unsupported, filters with removable URL-synced chips, and records demand that persists across reload',
      steps: [
        'open /dashboard/simulate/environments, click Build environment, and click Browse all to enter ?view=worlds',
        'open Add open environment and submit a non-GitHub/OpenReward URL to confirm inline refusal',
        'submit a unique GitHub repository URL and inspect the immediate unread detail drawer and highlighted card',
        'apply Support and Search filters, remove a single filter chip, clear all filters, and deep-link with URL query params',
        'click Tell us you need this on the added card and reload the page to confirm persistence',
        'verify backend API refusal, idempotent link/interest replay, and Postgres rows in both catalogue tables',
      ],
      browserChecks: [
        'Build environment -> Browse all navigates to ?view=worlds&from=build and renders the Catalogue heading, subtitle, and all 8 filter/sort comboboxes',
        'invalid non-GitHub/OpenReward URL marks the field invalid with the 1-line supported-hosts error',
        'valid GitHub link answers 201, opens the honest unread drawer ("Not read yet"), and renders the highlighted card as Discovered · Unsupported with Not runnable and no unread task count or runnable button',
        'Support and Search filters sync to URL params and Active filters chips; removing one chip drops only that param, Clear all preserves view=worlds, and direct URL deep-linking restores the chips',
        'Tell us you need this updates the card to role="status" "Thanks, noted · 1" and persists after a full page reload',
      ],
      backendChecks: [
        'POST /simulate/api/harness-releases/catalogue/open-environments/ returns 201 for a valid GitHub link and persists a row in simulate_harness_catalogue_external_entry',
        'POST /simulate/api/harness-releases/catalogue/open-environments/ returns 400 unsupported_open_environment_url for an unsupported host and writes 0 rows',
        'replaying the same GitHub link returns 200 with created: false without duplicating the DB row',
        'POST /simulate/api/harness-releases/catalogue/interest/ returns 200 idempotently with interest_count: 1 and persists 1 row in simulate_harness_catalogue_interest',
        'GET /simulate/api/harness-releases/catalogue/ returns the added entry with user_requested: true, interest_count: 1, and can_run: false',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // 6 UI_READY browser steps (360s) + API/PG checks + 60s headroom.
    test.setTimeout(420_000);
    const runSlug = `sim57-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const repoOwner = 'future-agi-e2e';
    const repoName = `open-env-${runSlug}`;
    const githubUrl = `https://github.com/${repoOwner}/${repoName}`;
    const expectedName = `${repoOwner}/${repoName}`;
    const expectedEntryKey = `ext:github/${repoOwner}/${repoName.toLowerCase()}`;
    const expectedCanonicalUrl = `https://github.com/${repoOwner}/${repoName.toLowerCase()}`;
    const invalidUrl = `https://evil.example.com/${runSlug}/env`;

    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        githubUrl,
        expectedEntryKey,
        invalidUrl,
      }),
    });

    await test.step(
      'ui: open Build environment drawer and navigate via Browse all into ?view=worlds Catalogue',
      async () => {
        await page.goto(ENVIRONMENTS);
        await expect(page).toHaveURL(exactPath(ENVIRONMENTS), { timeout: UI_READY });

        await page.getByRole('button', { name: 'Build environment' }).click();
        await expect(page).toHaveURL(exactPath(`${ENVIRONMENTS}?build=`), {
          timeout: UI_READY,
        });

        const browseBtn = page.getByRole('button', {
          name: /^Browse all(?:\s+\d+)?$/,
        });
        await expect(browseBtn).toBeVisible({ timeout: UI_READY });
        await browseBtn.click();

        await expect(page).toHaveURL(
          (url) =>
            url.pathname === ENVIRONMENTS &&
            url.searchParams.get('view') === 'worlds' &&
            url.searchParams.get('from') === 'build',
          { timeout: UI_READY },
        );
        await expect(
          page.getByRole('heading', { name: 'Catalogue' }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          page.getByText(CATALOGUE_SUBTITLE, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        // Count text renders only after the initial GET /catalogue/ query succeeds.
        await expect(page.getByText(/^\d+\s+environments?$/).first()).toBeVisible({
          timeout: UI_READY,
        });
        for (const label of FILTER_LABELS) {
          await expect(
            page.getByRole('combobox', { name: label }),
          ).toBeVisible({ timeout: UI_READY });
        }
      },
      { timeout: UI_READY },
    );

    const dialog = page.getByRole('dialog');
    const urlInput = dialog.getByLabel('Environment URL');
    const addLinkBtn = dialog.getByRole('button', { name: 'Add link' });

    await test.step(
      'ui: refuse an unsupported non-GitHub/OpenReward URL inline without writing to Postgres',
      async () => {
        await page.getByRole('button', { name: 'Add open environment' }).click();
        await expect(dialog).toBeVisible({ timeout: UI_READY });

        await urlInput.fill(invalidUrl);
        await addLinkBtn.click();

        await expect(urlInput).toHaveAttribute('aria-invalid', 'true', {
          timeout: UI_READY,
        });
        await expect(
          dialog.getByText(INVALID_URL_ERROR, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });

        const badRows = await probe.pg<{ total: string }>(
          'SELECT count(*)::text AS total FROM simulate_harness_catalogue_external_entry WHERE organization_id = $1 AND canonical_url = $2 AND deleted = false',
          [actor.organizationId, invalidUrl],
        );
        expect(badRows[0]?.total).toBe('0');
      },
      { timeout: UI_READY },
    );

    const addedCard = page.locator(`li[data-entry-key="${expectedEntryKey}"]`);

    await test.step(
      'ui: submit a valid GitHub link, verify 201 + unread drawer + Discovered · Unsupported card + Postgres row',
      async () => {
        await urlInput.fill(githubUrl);
        const [addRes] = await Promise.all([
          page.waitForResponse(
            (res) =>
              res.request().method() === 'POST' &&
              res.url().includes(OPEN_ENVS_API),
            { timeout: UI_READY },
          ),
          addLinkBtn.click(),
        ]);
        expect(addRes.status()).toBe(201);
        const addBody = (await addRes.json()) as AddOpenEnvPayload;
        expect(addBody.created).toBe(true);
        expect(addBody.entry).toMatchObject({
          entry_key: expectedEntryKey,
          name: expectedName,
          source_kind: 'open_environments',
          source_host: 'GitHub',
          source_url: expectedCanonicalUrl,
          support_status: 'discovered_unsupported',
          support_label: 'Discovered · Unsupported',
          can_run: false,
          tasks_count: null,
          splits: [],
          rl_access: 'not_runnable',
        });

        await expect(dialog).toBeHidden({ timeout: UI_READY });
        await expect(page).toHaveURL(
          (url) =>
            url.pathname === ENVIRONMENTS &&
            url.searchParams.get('view') === 'worlds' &&
            url.searchParams.get('source') === 'open_environments',
          { timeout: UI_READY },
        );

        // Newly added link opens its detail drawer immediately with honest unread state.
        const entryDrawer = page
          .locator('.MuiDrawer-paper')
          .filter({ hasText: expectedName });
        await expect(
          entryDrawer.getByText('Not read yet', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          entryDrawer.getByText(EXTERNAL_SUPPORT_NOTE, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await entryDrawer.getByRole('button', { name: 'Close' }).click();
        await expect(entryDrawer).toBeHidden({ timeout: UI_READY });

        await expect(
          page.getByText(
            `${expectedName} was added as Discovered · Unsupported. It cannot run until an adapter is verified.`,
            { exact: true },
          ),
        ).toBeVisible({ timeout: UI_READY });

        await expect(addedCard).toBeVisible({ timeout: UI_READY });
        await expect(addedCard).toHaveAttribute('data-highlighted', 'true');
        const supportTags = addedCard.locator('[data-support-status]');
        await expect(supportTags).toHaveCount(1);
        await expect(supportTags.first()).toHaveAttribute(
          'data-support-status',
          'discovered_unsupported',
        );
        await expect(supportTags.first()).toHaveText('Discovered · Unsupported');
        await expect(addedCard).toContainText('Not runnable');
        await expect(addedCard).not.toContainText(/\btasks?\b/i);
        await expect(
          addedCard.getByRole('button', { name: 'Use with my agent' }),
        ).toHaveCount(0);

        const sourceLink = addedCard.getByRole('link', {
          name: /View on source/,
        });
        await expect(sourceLink).toHaveAttribute('href', expectedCanonicalUrl);
        await expect(sourceLink).toHaveAttribute('target', '_blank');
        await expect(
          addedCard.getByRole('button', { name: 'Tell us you need this' }),
        ).toBeEnabled();

        const externalRows = await probe.pg<{
          entry_key: string;
          name: string;
          source_host: string;
          canonical_url: string;
          support_status: string;
        }>(
          'SELECT entry_key, name, source_host, canonical_url, support_status FROM simulate_harness_catalogue_external_entry WHERE organization_id = $1 AND entry_key = $2 AND deleted = false',
          [actor.organizationId, expectedEntryKey],
        );
        expect(externalRows).toEqual([
          {
            entry_key: expectedEntryKey,
            name: expectedName,
            source_host: 'github',
            canonical_url: expectedCanonicalUrl,
            support_status: 'discovered_unsupported',
          },
        ]);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: filter with Support + debounced Search, remove one chip, clear all, and restore via URL deep-link',
      async () => {
        // Select Support = Discovered · Unsupported (guaranteed present in facets from our added entry).
        await page.getByRole('combobox', { name: 'Support' }).click();
        await page
          .getByRole('option', { name: /Discovered · Unsupported/ })
          .click();

        await page
          .getByRole('textbox', { name: 'Search catalogue' })
          .fill(repoName);

        await expect(page).toHaveURL(
          (url) =>
            url.pathname === ENVIRONMENTS &&
            url.searchParams.get('view') === 'worlds' &&
            url.searchParams.get('source') === 'open_environments' &&
            url.searchParams.get('support') === 'discovered_unsupported' &&
            url.searchParams.get('q') === repoName,
          { timeout: UI_READY },
        );

        const chipBar = page.getByLabel('Active filters');
        await expect(
          chipBar.getByText(`Search: ${repoName}`, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          chipBar.getByText('Support: Discovered · Unsupported', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          chipBar.getByText('Source: Open environments', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(addedCard).toBeVisible({ timeout: UI_READY });
        await expect(page.getByText(/^1 of \d+ environments$/)).toBeVisible({
          timeout: UI_READY,
        });

        // Remove only the Support chip and verify Source + Search remain intact.
        const supportChip = chipBar
          .locator('.MuiChip-root')
          .filter({ hasText: 'Support: Discovered · Unsupported' });
        await supportChip.locator('.MuiChip-deleteIcon').click();

        await expect(page).toHaveURL(
          (url) =>
            url.pathname === ENVIRONMENTS &&
            url.searchParams.get('view') === 'worlds' &&
            url.searchParams.get('source') === 'open_environments' &&
            !url.searchParams.has('support') &&
            url.searchParams.get('q') === repoName,
          { timeout: UI_READY },
        );
        await expect(
          chipBar.getByText('Support: Discovered · Unsupported', { exact: true }),
        ).toHaveCount(0);
        await expect(
          chipBar.getByText('Source: Open environments', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });

        // Clear all drops filter query params while staying on ?view=worlds.
        await chipBar.getByRole('button', { name: 'Clear all' }).click();
        await expect(page).toHaveURL(
          (url) =>
            url.pathname === ENVIRONMENTS &&
            url.searchParams.get('view') === 'worlds' &&
            !url.searchParams.has('source') &&
            !url.searchParams.has('support') &&
            !url.searchParams.has('q'),
          { timeout: UI_READY },
        );
        await expect(chipBar).toHaveCount(0);

        // Deep-linking with URL query params restores filter chips and matching card.
        const filteredUrl = `${ENVIRONMENTS}?view=worlds&source=open_environments&support=discovered_unsupported&q=${encodeURIComponent(repoName)}`;
        await page.goto(filteredUrl);
        await expect(
          page
            .getByLabel('Active filters')
            .getByText('Support: Discovered · Unsupported', { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(addedCard).toBeVisible({ timeout: UI_READY });
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: click Tell us you need this and verify Thanks, noted persists after reload + Postgres row',
      async () => {
        const interestBtn = addedCard.getByRole('button', {
          name: 'Tell us you need this',
        });
        const [interestRes] = await Promise.all([
          page.waitForResponse(
            (res) =>
              res.request().method() === 'POST' &&
              res.url().includes(INTEREST_API),
            { timeout: UI_READY },
          ),
          interestBtn.click(),
        ]);
        expect(interestRes.status()).toBe(200);
        const interestBody = (await interestRes.json()) as InterestPayload;
        expect(interestBody).toEqual({
          entry_key: expectedEntryKey,
          requested: true,
          interest_count: 1,
        });

        await expect(addedCard.getByRole('status')).toContainText(
          'Thanks, noted',
          { timeout: UI_READY },
        );
        await expect(addedCard.getByRole('status')).toContainText('· 1', {
          timeout: UI_READY,
        });
        await expect(interestBtn).toHaveCount(0);

        // Full reload reads persisted interest state from Postgres via GET /catalogue/.
        await page.reload();
        await expect(addedCard).toBeVisible({ timeout: UI_READY });
        await expect(addedCard.getByRole('status')).toContainText(
          'Thanks, noted',
          { timeout: UI_READY },
        );
        await expect(addedCard.getByRole('status')).toContainText('· 1', {
          timeout: UI_READY,
        });

        const interestRows = await probe.pg<{ total: string }>(
          'SELECT count(*)::text AS total FROM simulate_harness_catalogue_interest WHERE organization_id = $1 AND entry_key = $2 AND deleted = false',
          [actor.organizationId, expectedEntryKey],
        );
        expect(interestRows[0]?.total).toBe('1');
      },
      { timeout: UI_READY },
    );

    // API + Postgres storage lane: backend SSRF-safe validation, idempotent replay, and catalogue contract.
    const badApiRes = await actor.api.request<ErrorEnvelope>(
      'post',
      OPEN_ENVS_API,
      { data: { url: invalidUrl } },
    );
    expect(badApiRes.status).toBe(400);
    expect(badApiRes.body.error).toBe('unsupported_open_environment_url');

    const badRowsAfterApi = await probe.pg<{ total: string }>(
      'SELECT count(*)::text AS total FROM simulate_harness_catalogue_external_entry WHERE organization_id = $1 AND canonical_url = $2 AND deleted = false',
      [actor.organizationId, invalidUrl],
    );
    expect(badRowsAfterApi[0]?.total).toBe('0');

    const dupLinkRes = await actor.api.request<AddOpenEnvPayload>(
      'post',
      OPEN_ENVS_API,
      { data: { url: githubUrl } },
    );
    expect(dupLinkRes.status).toBe(200);
    expect(dupLinkRes.body.created).toBe(false);
    expect(dupLinkRes.body.entry.entry_key).toBe(expectedEntryKey);

    const dupInterestRes = await actor.api.request<InterestPayload>(
      'post',
      INTEREST_API,
      { data: { entry_key: expectedEntryKey } },
    );
    expect(dupInterestRes.status).toBe(200);
    expect(dupInterestRes.body).toEqual({
      entry_key: expectedEntryKey,
      requested: true,
      interest_count: 1,
    });

    const catRes = await actor.api.request<CatalogueListPayload>(
      'get',
      CATALOGUE_API,
      { params: { source: 'open_environments', q: repoName } },
    );
    expect(catRes.status).toBe(200);
    expect(catRes.body.filtered_total).toBe(1);
    expect(catRes.body.results[0]).toMatchObject({
      entry_key: expectedEntryKey,
      name: expectedName,
      support_status: 'discovered_unsupported',
      can_run: false,
      user_requested: true,
      interest_count: 1,
    });
  },
);
