import { test } from '../../lib/scope-actors';
import {
  AGREEMENT_STALE,
  API_CONCURRENCY,
  QUEUES,
  QUEUE_PAGE,
  UI_CONCURRENCY,
  UI_READY,
  countCell,
  expect,
  labelRow,
  noHorizontalOverflow,
  popup,
  runPool,
  seedAgreementQueue,
  trigger,
  type Envelope,
  type Item,
} from './agreement-drilldown.parts';

// Companion of ANNOT-E2E-005 (agreement-drilldown.spec.ts): runs light/dark
// long-label overflow, 403/404 unavailable-item recovery, and live agreement
// refetch on resolution and label/score deletion on a separate worker/shard.
test('ANNOT-E2E-005: long label themes, unavailable-item recovery, and live agreement refetch', async ({ browser, scopeActors: scopes }, testInfo) => {
  // 180s pooled seed + 1*UI_READY themes + 4*UI_READY errors + 2*2*UI_READY refetch.
  test.setTimeout(900_000);
  const prefix = `e2e-annot5r-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const {
    owner, actors, labels, queue, items, agreementPath,
    submit, agreement, detailPath, openAgreement, assertList, screenshot,
  } = await seedAgreementQueue(scopes, testInfo, prefix);

  const themes = ['light', 'dark'] as const;
  const backgrounds = new Array<string>(themes.length);
  await runPool(themes, UI_CONCURRENCY, async (theme, index) => {
    const themeContext = await scopes.openContext(browser, actors.annotator);
    try {
      await themeContext.addInitScript(mode => localStorage.setItem('settings', JSON.stringify({
        themeMode: mode, themeDirection: 'ltr', themeContrast: 'default', themeLayout: 'vertical', themeStretch: false,
      })), theme);
      const page = await themeContext.newPage();
      page.setDefaultTimeout(UI_READY);
      await page.setViewportSize({ width: 1440, height: 1100 });
      await test.step(`long label in ${theme}`, async () => {
        const displayed = await openAgreement(page, 'annotator');
        backgrounds[index] = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
        await noHorizontalOverflow(labelRow(page, labels[2]).locator('xpath=..'));
        await expect(page.getByRole('cell', { name: labels[2].name, exact: true })).toHaveAttribute('title', labels[2].name);
        await trigger(page, labels[2]).click();
        const dialog = await assertList(page, labels[2], displayed);
        await noHorizontalOverflow(dialog);
        await expect(dialog.getByText(`Disagreed Items: ${labels[2].name}`, { exact: true })).toHaveAttribute('title', labels[2].name);
        await expect(dialog.getByRole('button', { name: /^Item #/ }).first()).toBeVisible();
        await screenshot(page, `long-label-${theme}`);
        await page.keyboard.press('Escape');
      }, { timeout: UI_READY });
    } finally {
      await themeContext.close();
    }
  });
  expect(backgrounds[1]).not.toBe(backgrounds[0]);

  const context = await scopes.openContext(browser, actors.annotator);
  try {
    const page = await context.newPage();
    // Before the first load, so React Query's Date.now() and timers are the
    // fake clock's; it then runs at real speed until reconnect() jumps it.
    await page.clock.install();
    page.setDefaultTimeout(UI_READY);
    await page.setViewportSize({ width: 1440, height: 1100 });
    const recover = async (status: 403 | 404, item: Item) => {
      const responsePromise = page.waitForResponse(r => new URL(r.url()).pathname === detailPath(item), { timeout: UI_READY });
      await popup(page, labels[1]).getByRole('button', { name: `Item #${item.id.slice(0, 8)}`, exact: true }).click();
      expect((await responsePromise).status()).toBe(status);
      const heading = status === 403 ? 'Item access denied' : 'Item not found';
      await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByTestId('annotation-workspace-root')).toHaveCount(0);
      await expect(page.getByText('Something went wrong', { exact: true })).toHaveCount(0);
      // Assert the persistent page, not a notistack toast that disappears in 5s.
      await expect(page.getByRole('alert').filter({ hasText: status === 403 ? 'assigned to another annotator' : 'deleted or is no longer available' })).toBeVisible();
      await screenshot(page, `item-${status}-recovery`);
      await page.getByRole('button', { name: 'Back to Queue', exact: true }).click();
      await expect(page).toHaveURL(url => url.pathname === `${QUEUE_PAGE}${queue.id}`, { timeout: UI_READY });
      await expect(page.getByRole('tab', { name: 'Agreement', exact: true })).toBeVisible({ timeout: UI_READY });
    };
    await test.step('real assignment denial and recovery', async () => {
      await openAgreement(page, 'annotator');
      await trigger(page, labels[1]).click();
      await recover(403, items[0]);
    }, { timeout: 2 * UI_READY });
    await test.step('real deletion after the list opens and recovery', async () => {
      await openAgreement(page, 'annotator');
      await trigger(page, labels[1]).click();
      await owner.api.delete(`${QUEUES}${queue.id}/items/${items[2].id}/`);
      await recover(404, items[2]);
    }, { timeout: 2 * UI_READY });

    // Keep the popup mounted across the backend mutation. A reload would hide the
    // disappearing-anchor defect even without the product fix.
    const reconnect = async () => {
      await page.clock.fastForward(AGREEMENT_STALE);
      await context.setOffline(true);
      await expect.poll(() => page.evaluate(() => navigator.onLine)).toBe(false);
      const refetched = page.waitForResponse(r => new URL(r.url()).pathname === agreementPath && r.status() === 200,
        { timeout: UI_READY });
      await context.setOffline(false);
      await refetched;
    };
    await test.step('resolve all disagreements while the popup remains open', async () => {
      await openAgreement(page, 'annotator');
      await trigger(page, labels[1]).click();
      await Promise.all(items.slice(0, 2).map(item => submit(actors.dual, item, [10, 10, 90])));
      const updated = await agreement(actors.annotator);
      expect(updated.labels[labels[1].id].disagreement_count).toBe(0);
      expect(updated.labels[labels[1].id].disagreement_items).toEqual([]);
      await reconnect();
      await expect(page.getByRole('dialog')).toHaveCount(0, { timeout: UI_READY });
      await expect(countCell(page, labels[1])).toHaveText('0');
      await expect(page.getByRole('region', { name: 'Agreement results' })).toBeFocused();
      await screenshot(page, 'resolved-popup-closed');
    }, { timeout: 2 * UI_READY });
    await test.step('remove the selected label and its 54 synthetic scores while the popup remains open', async () => {
      await trigger(page, labels[2]).click();
      // calculate_agreement groups live Scores, not queue-label bindings. Removing
      // the binding alone retains historical agreement. Delete only this synthetic
      // label's scores via the public owner-authorized endpoint to remove its result.
      const remainingItems = items.filter(it => it.id !== items[2].id);
      const perItemIds = new Array<string[]>(remainingItems.length);
      await runPool(remainingItems, API_CONCURRENCY, async (item, index) => {
        const scores = await owner.api.get<Envelope<{ id: string; label_id: string }[]>>(
          `${QUEUES}${queue.id}/items/${item.id}/annotations/`);
        perItemIds[index] = scores.result.filter(score => score.label_id === labels[2].id).map(score => score.id);
      });
      const scoreIds = perItemIds.flat();
      expect(scoreIds).toHaveLength(54);
      const beforeRemoval = (await agreement(actors.annotator)).labels[labels[2].id];
      await owner.api.post(`${QUEUES}${queue.id}/remove-label/`, { label_id: labels[2].id });
      const afterRemoval = (await agreement(actors.annotator)).labels[labels[2].id];
      expect(afterRemoval.disagreement_count).toBe(beforeRemoval.disagreement_count);
      expect(afterRemoval.disagreement_items).toEqual(beforeRemoval.disagreement_items);
      // model_hub/views/scores.py:destroy permits the creating annotator or org owner.
      await runPool(scoreIds, API_CONCURRENCY, async id => {
        await owner.api.delete(`/model-hub/scores/${id}/`);
      });
      expect((await agreement(actors.annotator)).labels[labels[2].id]).toBeUndefined();
      await reconnect();
      await expect(page.getByRole('dialog')).toHaveCount(0, { timeout: UI_READY });
      await expect(labelRow(page, labels[2])).toHaveCount(0);
      await expect(page.getByRole('region', { name: 'Agreement results' })).toBeFocused();
      await screenshot(page, 'removed-label-popup-closed');
    }, { timeout: 2 * UI_READY });
  } finally {
    await context.close();
  }
});
