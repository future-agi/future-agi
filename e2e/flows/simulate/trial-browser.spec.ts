import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// Browser-side waits: one navigation's first paint, not a stage.
const UI_READY = 60_000;
// Paths from futureagi/simulate/urls.py (v3/call-executions and its browser/).
const CALLS = '/simulate/v3/call-executions';
// Copy from frontend/src/sections/simulate/environments/workspace/runs/detail/trialBrowser.constants.js and
// trialChanges.constants.js (blockedCall: "<host> ×<count>").
const BROWSER_TAB = 'Browser';
const BLOCKED_HEADING = 'Refused in the browser';

// Wire shapes from futureagi/simulate/selectors/browser_evidence.py (BrowserEvidence) and the call detail's
// browser_environment flag.
interface CallDetail { browser_environment: boolean }
interface Screenshot { when: string; url: string; tab: number | null; kept: boolean; picture_url: string | null }
interface Browser {
  state: string;
  screenshots: Screenshot[];
  blocked_source: string;
  blocked?: { host: string; what?: string; count: number }[];
  file_url?: string;
}
// Copy from trialBrowser.constants.js (download) and trialChanges.constants.js (tab).
const DOWNLOAD = 'Download the browser\'s record';
const WORLD_STATE_TAB = 'World state';

const trialPage = (seed: { environmentId: string; runTestId?: string; testExecutionId?: string;
  callExecutionId?: string }) => `/dashboard/simulate/environments/${seed.environmentId}/runs/${seed.runTestId}`
  + `/${seed.testExecutionId}?rowId=${seed.callExecutionId}`;

// A stored object's link names its key, alk-harness/<organization>/<environment>/<digest> (the seed's _store); a
// signed link carries its signature after a "?", so the path is compared, not the whole link.
const objectPath = (url: string | null | undefined) => new URL(url ?? '', 'http://unused').pathname;

test('SIM-E2E-047: A trial of a browser environment shows its browser\'s screenshot, the pages it was refused and '
  + 'its record to download', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-047', area: 'simulate',
    userGoal: 'A developer opens a trial of a browser environment and sees what its browser did: the screenshot '
      + 'it took with the page\'s address, the pages it was refused whether the trial had a world door or not, and '
      + 'a link to download the browser\'s record; a trial of an environment with no browser has no Browser entry',
    steps: ['seed a browser environment and one finished trial with no world door: its screenshot and its '
              + 'world_state file stored (e2e/lib/harness_environment_seed.py, trial: browser)',
            'seed a browser environment and one finished trial with a world door: its screenshot and '
              + 'its browser file stored, and its record naming the agent\'s browser refusal (trial: browser_door)',
            'seed an environment with no browser and one finished trial',
            'read each trial (GET v3/call-executions/<id>) and each browser trial\'s browser (GET .../browser/)',
            'open the no-door trial and its Browser entry',
            'open the door trial\'s Browser entry',
            'open the other trial'],
    backendChecks: ['both browser trials are of a browser environment and the other is not',
                    'the no-door trial\'s browser lists one kept screenshot of the minted page, whose picture link '
                      + 'names the seeded screenshot\'s object',
                    'the no-door trial\'s refusals come from its file and name the minted host as a page',
                    'each browser trial offers its browser file for download, by the seeded file\'s object',
                    'the door trial\'s refusals come from its record'],
    browserChecks: ['the no-door trial\'s Browser entry captions the screenshot "Page loaded · Tab 1 · <minted '
                      + 'page>" and shows the picture the API links',
                    'it lists the minted host under Pages blocked',
                    'its download link is the API\'s file link',
                    'the door trial\'s Browser entry lists its own minted host under Pages blocked, from its record, '
                      + 'and its download link',
                    'the other trial has no Browser entry'],
  }),
}, async ({ page, actor }, testInfo) => {
  // Three seeds through the backend container (one Django start-up each, up to 60 s on CI), five API reads, and three
  // page loads whose browser expects are each bounded by UI_READY (about three of them near it): 180 + 180 s, plus
  // 60 s headroom.
  test.setTimeout(420_000);
  const seed = seedHarnessEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    refunds: 1, lookups: 1, trial: 'browser' });
  const door = seedHarnessEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    refunds: 1, lookups: 1, trial: 'browser_door' });
  const plain = seedHarnessEnvironment({ organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    refunds: 1, lookups: 1, actors: true, trial: true });
  await testInfo.attach('seeded', { contentType: 'application/json',
    body: JSON.stringify({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, seed, door,
      plain }) });
  const pageUrl = seed.browserPage as string;
  const refusedHost = seed.refusedHost as string;
  const doorHost = door.refusedHost as string;
  const stored = (one: typeof seed, digest: string | undefined) => new RegExp(
    `/${one.environmentId}/${digest as string}$`);

  await test.step('api: only the browser trials are of a browser environment', async () => {
    for (const one of [seed, door]) {
      const browserTrial = await actor.api.get<CallDetail>(`${CALLS}/${one.callExecutionId}/`);
      expect(browserTrial.browser_environment).toBe(true);
    }
    const plainTrial = await actor.api.get<CallDetail>(`${CALLS}/${plain.callExecutionId}/`);
    expect(plainTrial.browser_environment).toBe(false);
  });

  const browser = await test.step('api: the no-door trial\'s browser lists its screenshot, the page it was refused '
    + 'and its file', async () => {
    const shown = await actor.api.get<Browser>(`${CALLS}/${seed.callExecutionId}/browser/`);
    expect(shown.state).toBe('listed');
    expect(shown.screenshots.map((one) => [one.when, one.url, one.tab, one.kept])).toEqual([
      ['load', pageUrl, 1, true],
    ]);
    expect(objectPath(shown.screenshots[0].picture_url)).toMatch(stored(seed, seed.screenshotDigest));
    expect(shown.blocked_source).toBe('file');
    expect(shown.blocked?.map((one) => [one.host, one.what, one.count])).toEqual([
      [refusedHost, 'navigation', 1],
    ]);
    expect(objectPath(shown.file_url)).toMatch(stored(seed, seed.browserFileDigest));
    return shown;
  });

  const doorBrowser = await test.step('api: the door trial\'s refusals come from its record, and its file is '
    + 'offered', async () => {
    const shown = await actor.api.get<Browser>(`${CALLS}/${door.callExecutionId}/browser/`);
    expect(shown.blocked_source).toBe('record');
    expect(objectPath(shown.file_url)).toMatch(stored(door, door.browserFileDigest));
    return shown;
  });

  await test.step('browser: the no-door trial\'s Browser entry shows the screenshot, the refused page and the '
    + 'download', async () => {
    await page.goto(trialPage(seed));
    await page.getByRole('tab', { name: BROWSER_TAB }).click({ timeout: UI_READY });
    const panel = page.getByTestId('trial-browser');
    await expect(panel).toBeVisible({ timeout: UI_READY });
    const shots = panel.getByTestId('browser-screenshot');
    await expect(shots.locator('figcaption')).toHaveText([`Page loaded · Tab 1 · ${pageUrl}`], { timeout: UI_READY });
    await expect(shots.getByRole('img', { name: `Screenshot of ${pageUrl}` }))
      .toHaveAttribute('src', browser.screenshots[0].picture_url as string, { timeout: UI_READY });
    await expect(panel.getByText(BLOCKED_HEADING)).toBeVisible({ timeout: UI_READY });
    await expect(panel.getByTestId('blocked-page')).toHaveText([`${refusedHost} ×1`], { timeout: UI_READY });
    await expect(panel.getByRole('link', { name: DOWNLOAD }))
      .toHaveAttribute('href', browser.file_url as string, { timeout: UI_READY });
  });

  await test.step('browser: the door trial\'s Browser entry shows the refusal its record names', async () => {
    await page.goto(trialPage(door));
    await page.getByRole('tab', { name: BROWSER_TAB }).click({ timeout: UI_READY });
    const panel = page.getByTestId('trial-browser');
    await expect(panel).toBeVisible({ timeout: UI_READY });
    // The browser's own answer for a door trial has no blocked list (blocked_source "record"): this list is the
    // record's, read from the trial's state. (Whether World state shows is the stack's HARNESS_ACTORS_ENABLED, on for
    // e2e, so it is not checked here.)
    await expect(panel.getByTestId('blocked-page')).toHaveText([`${doorHost} ×1`], { timeout: UI_READY });
    await expect(panel.getByRole('link', { name: DOWNLOAD }))
      .toHaveAttribute('href', doorBrowser.file_url as string, { timeout: UI_READY });
  });

  await test.step('browser: a trial of an environment with no browser has no Browser entry', async () => {
    await page.goto(trialPage(plain));
    // World state shows once the trial's detail is read; the Browser entry is decided by the same read.
    await expect(page.getByRole('tab', { name: WORLD_STATE_TAB })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('tab', { name: BROWSER_TAB })).toHaveCount(0, { timeout: UI_READY });
  });
});
