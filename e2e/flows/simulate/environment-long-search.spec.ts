import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Coverage this flow does not claim, and what covers it instead:
// - The same limit on the other two environment searches (Use persona in an environment, Run in more environments):
//   frontend/src/api/simulate-environments/__tests__/harnessEnvironments.test.js, the request all of them make.
// - A long search arriving in the page's address: components/__tests__/EnvironmentFilters.test.jsx.
//
// Deliberate failures, one run per check; each must fail on that check and no earlier one.
// Not run locally: CI's E2E job is this flow's only run, and none of these has been watched failing.
// 1. drop the box's maxLength and the trims in EnvironmentFilters.jsx and harnessEnvironments.js: the request carries
//    300 characters.
// 2. give both environments one name: the page lists two rows, not one.
// 3. read the list through the API with the twin's name: the twin's id, not the environment's.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Pinned from frontend/src/api/simulate-environments/harnessEnvironments.js (environmentsPath, environmentPath).
const LIST = '/simulate/api/harness-environments/';
const ENVIRONMENT = (env: string) => `${LIST}${env}/`;
// The longest search and the longest name the server takes: futureagi/simulate/serializers/harness_environment.py
// (HarnessEnvironmentListQuerySerializer.search, HarnessEnvironmentRenameSerializer.name).
const LIMIT = 255;
// The way in, as SIM-E2E-074 pins it: the sidebar's link and the list's search box.
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';

interface EnvironmentList { count: number; results: { id: string }[] }
const idsOf = (list: EnvironmentList) => list.results.map((one) => one.id);

test(
  'SIM-E2E-134: a person pastes a very long text into the environment search and still finds the environment it names',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-134',
      area: 'simulate',
      userGoal:
        'A person pastes a text longer than the search takes into the environments list and still finds the environment it starts with, instead of an error',
      steps: [
        'seed two built environments (e2e/lib/harness_environment_seed.py) and rename them through the API to 255-character names that differ only in the last character',
        'sign in on the sign-in page and open Environments in the sidebar',
        'put the first environment\'s name with 45 more characters after it into the search box',
        'read the list',
      ],
      backendChecks: [
        'the list request carries exactly the first 255 characters, the environment\'s whole name, and answers 200 with that environment alone',
        'the list read through the API for the same 255 characters holds that environment alone',
      ],
      browserChecks: [
        'the search box holds the 255-character name, and the list shows that environment and not the other one',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // two seeds 120 s + sign in 120 s + the list and the search 120 s = 360 s, plus 60 s headroom.
    test.setTimeout(420_000);
    const mint = `e2e-long-${testInfo.workerIndex}-${Date.now().toString(36)}-`;
    const stem = mint.padEnd(LIMIT - 1, 'n');
    const names = { wanted: `${stem}a`, twin: `${stem}b` };
    expect(names.wanted).toHaveLength(LIMIT);

    const seeded = async (name: string) => {
      const { environmentId } = seedHarnessEnvironment({
        organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      });
      await actor.api.patch(ENVIRONMENT(environmentId), { name });
      return environmentId;
    };
    const wanted = await seeded(names.wanted);
    const twin = await seeded(names.twin);
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      wanted, twin, names, organizationId: actor.organizationId,
    }) });
    // Both are in the list under the part of the name they share, so only the last character tells them apart.
    const shared = await actor.api.get<EnvironmentList>(LIST, { search: stem });
    expect(idsOf(shared).sort()).toEqual([wanted, twin].sort());

    await test.step('sign in', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });
    const box = page.getByPlaceholder(ENV_SEARCH);
    await test.step('open the environments list', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
      await expect(box).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const searched = (response: Response) => {
      const url = new URL(response.url());
      return response.request().method() === 'GET' && url.pathname === LIST
        && (url.searchParams.get('search') ?? '').startsWith(mint);
    };
    const answer = await test.step('paste the long text', async () => {
      const answered = page.waitForResponse(searched, { timeout: UI_READY });
      // fill() changes the box once, as a paste does.
      await box.fill(names.wanted + 'x'.repeat(45), { timeout: UI_READY });
      return answered;
    }, { timeout: UI_READY });

    // Check 1.
    const sent = new URL(answer.url()).searchParams.get('search');
    await testInfo.attach('search', { contentType: 'application/json', body: JSON.stringify({
      sent, length: sent?.length, status: answer.status(),
    }) });
    expect(sent).toBe(names.wanted);
    expect(answer.status()).toBe(200);
    expect(idsOf((await answer.json()) as EnvironmentList)).toEqual([wanted]);

    // Browser check: the box, then the rows that carry the names' shared part.
    await expect(box).toHaveValue(names.wanted, { timeout: UI_READY });
    const rows = page.getByRole('row').filter({ hasText: mint });
    await expect(rows).toHaveCount(1, { timeout: UI_READY });
    await expect(rows.getByText(names.wanted, { exact: true })).toBeVisible({ timeout: UI_READY });

    // Check 2.
    const listed = await actor.api.get<EnvironmentList>(LIST, { search: names.wanted });
    expect(idsOf(listed)).toEqual([wanted]);
  },
);
