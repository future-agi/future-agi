import { test } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  API_CONCURRENCY,
  QUEUES,
  QUEUE_PAGE,
  UI_CONCURRENCY,
  UI_READY,
  countCell,
  expect,
  roleSets,
  runPool,
  seedAgreementQueue,
  trigger,
  type Agreement,
  type Detail,
  type Envelope,
  type Role,
} from './agreement-drilldown.parts';

// Annotation metadata is deliberately limited to the checks below; the separate
// history endpoint's assignment policy is not qualified by this frontend flow.
// Companion spec agreement-drilldown-theme-and-recovery.spec.ts runs the
// independent light/dark overflow, 403/404 recovery, and live refetch checks in
// parallel across workers/shards.
test('ANNOT-E2E-005: queue members drill into disagreements and recover from unavailable items', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ANNOT-E2E-005', area: 'annotations',
    userGoal: 'A queue member opens the exact disagreed item in the appropriate workspace and can recover when that item is unavailable',
    steps: [
      'seed synthetic dataset rows, numeric labels and four non-admin queue roles through public APIs',
      'read zero, three and twenty-five disagreements; open the exact capped list with five more',
      'use keyboard open, traversal, Escape and Enter to inspect the exact item in each role',
      'read a long label in light and dark without horizontal overflow',
      'open an unassigned and a deleted item, read a persistent explanation and return to the queue',
      'resolve disagreements, then remove a label and delete its synthetic scores; move the browser clock past each stale interval, reconnect and see the popup close',
    ],
    backendChecks: [
      'four non-admin viewer_roles and real agreement responses match the seeded 0/3/25 conflicts and capped item sets',
      'each role opens the exact source row and permitted score authors in review or annotate mode',
      'unassigned and deleted item navigation returns real 403 and 404 while the UI offers persistent queue recovery',
      'score corrections resolve disagreements; label removal retains historical agreement until all 54 synthetic label scores are deleted, then refetch closes the already-open popup',
    ],
  }),
}, async ({ browser, scopeActors: scopes }, testInfo) => {
  // 180s pooled seed + 2 waves x 4*UI_READY = 660s headroom.
  test.setTimeout(900_000);
  const prefix = `e2e-annot5-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const {
    roles, actors, labels, queue, items,
    agreement, detailPath, openAgreement, assertList, screenshot,
  } = await seedAgreementQueue(scopes, testInfo, prefix);

  const truthByRole = {} as Record<Role, Agreement>;
  await runPool(roles, API_CONCURRENCY, async role => {
    const actor = actors[role];
    const truth = await agreement(actor);
    const actualRoles = await actor.api.get<{ viewer_roles: string[] }>(`${QUEUES}${queue.id}/`);
    expect([...actualRoles.viewer_roles].sort()).toEqual([...roleSets[role]].sort());
    expect(labels.map(l => truth.labels[l.id].disagreement_count)).toEqual([0, 3, 25]);
    expect([...truth.labels[labels[1].id].disagreement_items].sort()).toEqual(items.slice(0, 3).map(i => i.id).sort());
    const capped = truth.labels[labels[2].id].disagreement_items;
    expect(capped).toHaveLength(20);
    expect(new Set(capped).size).toBe(20);
    expect(capped.every(id => items.slice(0, 25).some(item => item.id === id))).toBe(true);
    truthByRole[role] = truth;
  });

  // Roles are strictly read-only here; run at most 2 concurrent browser pages
  // per worker to stay inside the 4-browser single-Granian CI ceiling.
  await runPool(roles, UI_CONCURRENCY, async role => {
    const actor = actors[role];
    const truth = truthByRole[role];
    const context = await scopes.openContext(browser, actor);
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      await page.setViewportSize({ width: 1440, height: 1100 });
      await test.step(`${role}: truthful counts and capped list`, async () => {
        const displayed = await openAgreement(page, role);
        expect(displayed.labels[labels[2].id].disagreement_count).toBe(25);
        expect(displayed.labels[labels[2].id].disagreement_items).toHaveLength(20);
        expect(displayed.labels[labels[2].id].disagreement_items.every(id => items.slice(0, 25).some(item => item.id === id))).toBe(true);
        for (let i = 0; i < labels.length; i++) {
          await expect(countCell(page, labels[i])).toHaveText(String([0, 3, 25][i]), { timeout: UI_READY });
        }
        await expect(countCell(page, labels[0]).getByRole('button')).toHaveCount(0);
        await trigger(page, labels[2]).click();
        const dialog = await assertList(page, labels[2], displayed);
        await expect(dialog.getByText('+ 5 more disagreements', { exact: true })).toBeVisible();
        await page.keyboard.press('Escape');
        await expect(trigger(page, labels[2])).toBeFocused();
      }, { timeout: 2 * UI_READY });
      await test.step(`${role}: keyboard navigation to the exact permitted item`, async () => {
        const button = trigger(page, labels[1]);
        await button.focus();
        await page.keyboard.press('Enter');
        const dialog = await assertList(page, labels[1], truth);
        await expect(dialog.getByText(/more disagreements/)).toHaveCount(0);
        await page.keyboard.press('Tab');
        const links = dialog.getByRole('button', { name: /^Item #/ });
        await expect(links.nth(0)).toBeFocused();
        await page.keyboard.press('Tab');
        await expect(links.nth(1)).toBeFocused();
        await page.keyboard.press('Shift+Tab');
        await expect(links.nth(0)).toBeFocused();
        await page.keyboard.press('Escape');
        await expect(button).toBeFocused();
        await page.keyboard.press('Space');
        await expect(dialog).toBeVisible();
        const item = items[1];
        await dialog.getByRole('button', { name: `Item #${item.id.slice(0, 8)}`, exact: true }).focus();
        const mode = role === 'annotator' ? 'annotate' : 'review';
        const detailResponse = page.waitForResponse(r => new URL(r.url()).pathname === detailPath(item) &&
          (mode === 'annotate' || new URL(r.url()).searchParams.get('view_mode') === 'review'), { timeout: UI_READY });
        await page.keyboard.press('Enter');
        const response = await detailResponse;
        expect(response.status()).toBe(200);
        const detail = (await response.json() as Envelope<Detail>).result;
        expect(detail.item.id).toBe(item.id);
        expect(detail.item.source_content.row_id).toBe(item.rowId);
        const authors = [...new Set(detail.annotations.map(a => a.annotator))].sort();
        expect(authors).toEqual((mode === 'review' ? [actors.annotator.userId, actors.dual.userId] : [actor.userId]).sort());
        await expect(page).toHaveURL(url => url.pathname === `${QUEUE_PAGE}${queue.id}/annotate` &&
          url.searchParams.get('itemId') === item.id && url.searchParams.get('mode') === mode, { timeout: UI_READY });
        await expect(page.getByTestId('annotation-workspace-root')).toBeVisible({ timeout: UI_READY });
        await expect(page.getByText(item.marker, { exact: false }).first()).toBeVisible({ timeout: UI_READY });
        if (mode === 'review') await expect(page.locator('[data-review-label-id]').first()).toBeVisible();
        else {
          await expect(page.locator('[data-review-score-key]')).toHaveCount(0);
          await expect(page.getByRole('slider').first()).toBeVisible();
        }
        await screenshot(page, `${role}-exact-item`);
      }, { timeout: 2 * UI_READY });
    } finally {
      await context.close();
    }
  });
});
