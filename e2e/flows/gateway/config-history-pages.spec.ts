import { flowAnnotation } from '../../lib/flow-meta';
import { expect, signInThroughPage, test } from '../../lib/page-sign-in';

// agentcc/urls.py AgentccOrgConfigViewSet: list, diff and activate.
const CONFIGS = '/agentcc/org-configs/';
// AgentccGatewayViewSet.update_config: each save adds one version and activates it.
const SEED_URL = '/agentcc/gateways/default/update-config/';
// useOrgConfig.js HISTORY_PAGE_SIZE.
const PAGE_SIZE = 20;
const UI_READY = 60_000;

type HistoryPage = { result: { version: number }[]; next_before_version?: number };
type Stored = { id: string; version: number; is_active: boolean };

test('GW-E2E-074: An admin restores a config version that is older than the newest 20', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-074',
    area: 'gateway',
    userGoal: 'An admin finds and restores a gateway config version that is older than the newest 20',
    steps: [
      'save 23 config versions, then activate the second one',
      'sign in through the sign-in page and open AI Gateway, Gateway settings, Org config',
      'open the config history',
      'load the older versions',
      'activate the first saved version from there, after a look at what it changes',
    ],
    backendChecks: [
      'the first page holds the newest 20 stored versions and names where the next page starts',
      'the next page holds the stored versions right below them',
      'the first saved version becomes the only active one',
    ],
    browserChecks: [
      'the history names the active version while it is older than the versions shown, and marks it once it is loaded',
      'the confirm compares with that active version',
      'the restored version says who put it back into use, and which version was active before',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // The seeding, the sign-in and about ten waits of UI_READY.
  test.setTimeout(720_000);
  const name = `e2e-history-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const label = (index: number) => `${name}-${String(index).padStart(2, '0')}`;
  // Rate limiting stays off, so these limits hold back none of the worker's other specs.
  const rpm = (index: number) => 1_001 + index;
  const stored = () => probe.pg<Stored>(
    `SELECT id, version, is_active FROM agentcc_org_config
     WHERE organization_id = $1 AND NOT deleted ORDER BY version DESC`,
    [actor.organizationId],
  );
  const versionsOf = (rows: { version: number }[]) => rows.map(({ version }) => version);

  for (let index = 0; index < PAGE_SIZE + 3; index += 1) {
    await actor.api.post(SEED_URL, {
      rate_limiting: { enabled: false, global_rpm: rpm(index) },
      change_description: label(index),
    });
  }
  const seeded = await stored();
  const [active, target] = [seeded[PAGE_SIZE + 1], seeded[PAGE_SIZE + 2]];
  await actor.api.post(`${CONFIGS}${active.id}/activate/`, {});
  await testInfo.attach('seeded-versions', {
    body: JSON.stringify({ organization: actor.organizationId, name, active, target }),
    contentType: 'application/json',
  });

  const historyPage = async (act: () => Promise<void>): Promise<HistoryPage> => {
    const answer = page.waitForResponse(
      res => new URL(res.url()).pathname === CONFIGS && res.request().method() === 'GET',
      { timeout: UI_READY },
    );
    await act();
    const response = await answer;
    expect(response.status()).toBe(200);
    return response.json();
  };

  await signInThroughPage(page, actor, { timeout: UI_READY });
  await page.getByTestId('omega-product-switcher').click({ timeout: UI_READY });
  await page.getByRole('menuitem', { name: /AI Gateway/i }).click({ timeout: UI_READY });
  await page.getByRole('navigation', { name: 'AI Gateway' })
    .getByRole('link', { name: 'Gateway settings', exact: true }).click({ timeout: UI_READY });
  const first = await historyPage(() =>
    page.getByRole('tab', { name: 'Org config', exact: true }).click({ timeout: UI_READY }));
  const newest = versionsOf((await stored()).slice(0, PAGE_SIZE));
  expect(versionsOf(first.result)).toEqual(newest);
  expect(first.next_before_version).toBe(newest[PAGE_SIZE - 1]);

  await page.getByRole('button', { name: 'View history', exact: true }).click({ timeout: UI_READY });
  const drawer = page.getByRole('dialog', { name: 'Config history', exact: true });
  const shown = drawer.getByText(/^v\d+$/);
  const note = drawer.getByText(`v${active.version} is active. It is older than the versions shown here.`, { exact: true });
  const marked = drawer.getByRole('listitem').filter({ has: page.getByText('Active', { exact: true }) });
  await expect(shown).toHaveText(newest.map(version => `v${version}`), { timeout: UI_READY });
  await expect(note).toBeVisible();
  await expect(marked).toHaveCount(0);

  const second = await historyPage(() =>
    drawer.getByRole('button', { name: 'Load older versions', exact: true }).click());
  const older = versionsOf((await stored()).slice(PAGE_SIZE, 2 * PAGE_SIZE));
  expect(versionsOf(second.result)).toEqual(older);
  await expect(shown).toHaveText([...newest, ...older].map(version => `v${version}`), { timeout: UI_READY });
  await expect(marked).toHaveCount(1);
  await expect(marked).toContainText(label(1));
  await expect(note).toHaveCount(0);

  await drawer.getByRole('listitem').filter({ hasText: label(0) })
    .getByRole('button', { name: 'Activate', exact: true }).click();
  const confirm = page.getByRole('dialog').filter({
    hasText: `Activate v${target.version} (replaces v${active.version})`,
  });
  // configChangeSentences.js: what the restore changes against the active version.
  await expect(confirm.getByRole('list', { name: 'Rate limiting changes' }).getByRole('listitem'))
    .toHaveText([/^Rate limit: 1,?002 → 1,?001 requests per minute$/], { timeout: UI_READY });
  await confirm.getByRole('button', { name: `Activate v${target.version}`, exact: true }).click();

  await expect(marked).toContainText(label(0), { timeout: UI_READY });
  await expect(marked).toHaveCount(1);
  await expect(marked).toContainText(
    new RegExp(`Put back into use .+ by .+, after v${active.version}(?!\\d)`),
    { timeout: UI_READY },
  );
  expect((await stored()).filter(row => row.is_active).map(row => row.id)).toEqual([target.id]);
});
