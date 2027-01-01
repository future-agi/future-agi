import { test, expect } from '../../lib/fixtures';
import { deleteDataset, seedDataset } from '../../lib/dataset-seed';
import { flowAnnotation } from '../../lib/flow-meta';

// model_hub/views/annotation_queues.py: AnnotationQueueViewSet and QueueItemViewSet.
const QUEUES = '/model-hub/annotation-queues/';
const QUEUES_PAGE = '/dashboard/annotations/queues';
const UI_READY = 60_000;

type Choice = 'A' | 'B' | 'tie';
interface PairwiseResults {
  result: {
    pairs: {
      status: string;
      source_a: { source_id: string };
      source_b: { source_id: string };
      tallies: Record<Choice, number>;
    }[];
    overall: { total_votes: number; tallies: Record<Choice, number>; win_rates: Record<Choice, number> };
  };
}

test('ANNOT-E2E-012: a pairwise queue goes from creation through two votes to its results in the browser', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ANNOT-E2E-012', area: 'annotations',
    userGoal: 'Compare answers two by two: create a pairwise queue, add pairs, vote with a reason and read which side wins',
    steps: ['create a queue in the mode Pairwise and activate it',
      'add one pair by the two row ids',
      'add a second pair by ticking two rows of a dataset',
      'start annotating, choose A for the first pair with a reason and Tie for the second one',
      'open the Analytics tab and read the results'],
    backendChecks: ['the queue is stored in the mode pairwise without labels',
      'it holds exactly the two pairs, each with its sources as A and B in the order chosen',
      'one vote is stored for each pair, the first one with the reason',
      'both pairs are completed'],
    browserChecks: ['the workspace shows both answers of the pair that is voted on',
      'the results show one vote for A, none for B and one tie, half of the votes each'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // 13 UI_READY steps, most of them seconds (600 s) + headroom.
  test.setTimeout(720_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize({ width: 1680, height: 1000 });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const queueName = `e2e-pairwise-${suffix}`;
  const datasetName = `e2e-answers-${suffix}`;
  const reason = `clearer answer ${suffix}`;
  const answers = ['short', 'long', 'polite', 'plain'].map((kind) => `a ${kind} answer ${suffix}`);
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: datasetName, columns: [{ name: 'answer', type: 'text' }], rows: answers.map((answer) => ({ answer })),
  });
  let queueId = '';
  try {
    await test.step('create a pairwise queue and activate it', async () => {
      await page.goto(QUEUES_PAGE, { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: /^Create queue$/i }).first().click();
      await page.getByRole('textbox', { name: 'Queue Name', exact: false }).fill(queueName);
      await page.getByRole('combobox', { name: 'Queue mode', exact: false }).click();
      await page.getByRole('option', { name: 'Pairwise', exact: true }).click();
      const created = page.waitForResponse((r) => new URL(r.url()).pathname === QUEUES
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Create annotation queue', exact: true }).click();
      const response = await created;
      expect(response.ok(), await response.text()).toBe(true);
      const stored = await probe.pg<{ id: string; mode: string }>(
        `SELECT id::text AS id, mode FROM model_hub_annotationqueue
          WHERE name = $1 AND organization_id = $2 AND NOT deleted`, [queueName, actor.organizationId]);
      expect(stored.map((queue) => queue.mode)).toEqual(['pairwise']);
      queueId = stored[0].id;
      await page.goto(`${QUEUES_PAGE}/${queueId}`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: 'Activate', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Activate', exact: true })).toHaveCount(0, { timeout: UI_READY });
    });

    const pairAdded = () => page.waitForResponse((r) => new URL(r.url()).pathname === `${QUEUES}${queueId}/items/add-pairs/`
      && r.request().method() === 'POST', { timeout: UI_READY });
    // The toolbar and the empty queue both offer it; the first one is as good as the other.
    const openAddPair = () => page.getByRole('button', { name: 'Add pair', exact: true }).first().click();

    await test.step('add the first pair by its two ids', async () => {
      await openAddPair();
      await page.getByRole('button', { name: 'Enter two IDs instead', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Add pair by ID', exact: true });
      await dialog.getByRole('textbox', { name: /^Source A ID/ }).fill(rowIds[0]);
      await dialog.getByRole('textbox', { name: /^Source B ID/ }).fill(rowIds[1]);
      const added = pairAdded();
      await dialog.getByRole('button', { name: 'Add pair', exact: true }).click();
      expect((await added).ok()).toBe(true);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    await test.step('add the second pair by ticking two rows', async () => {
      await openAddPair();
      await page.getByRole('button', { name: /^From Datasets/ }).click();
      await page.getByRole('combobox', { name: /^Dataset/ }).click();
      await page.getByRole('option', { name: datasetName, exact: true }).click();
      for (const rowId of rowIds.slice(2)) {
        await page.locator(`.ag-row[row-id="${rowId}"] .ag-checkbox-input`).first().click({ force: true });
      }
      await page.getByRole('button', { name: 'Add pair', exact: true }).last().click();
      const dialog = page.getByRole('dialog', { name: 'Add pair', exact: true });
      const added = pairAdded();
      await dialog.getByRole('button', { name: 'Add pair', exact: true }).click();
      expect((await added).ok()).toBe(true);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
    });

    const results = async () =>
      (await actor.api.get<PairwiseResults>(`${QUEUES}${queueId}/items/pairwise-results/`)).result;
    const sides = (pair: PairwiseResults['result']['pairs'][number]) =>
      [pair.source_a.source_id, pair.source_b.source_id];

    await test.step('API: the queue holds these two pairs', async () => {
      const { pairs, overall } = await results();
      expect(overall.total_votes).toBe(0);
      expect(pairs.map(sides).sort((a, b) => rowIds.indexOf(a[0]) - rowIds.indexOf(b[0])))
        .toEqual([[rowIds[0], rowIds[1]], [rowIds[2], rowIds[3]]]);
    });

    await test.step('vote on both pairs, whichever comes first', async () => {
      await page.goto(`${QUEUES_PAGE}/${queueId}`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: 'Start Annotating', exact: true }).click();
      const remaining = [
        { shows: [answers[0], answers[1]], choice: 'A is better', comment: reason },
        { shows: [answers[2], answers[3]], choice: 'Tie', comment: '' },
      ];
      while (remaining.length) {
        const visible = async () => {
          for (const [index, vote] of remaining.entries()) {
            if (await page.getByText(vote.shows[0]).first().isVisible()) return index;
          }
          return -1;
        };
        await expect.poll(visible, { timeout: UI_READY }).toBeGreaterThanOrEqual(0);
        const [vote] = remaining.splice(await visible(), 1);
        for (const answer of vote.shows) await expect(page.getByText(answer).first()).toBeVisible({ timeout: UI_READY });
        if (vote.comment) await page.getByRole('textbox', { name: 'Comment', exact: true }).fill(vote.comment);
        const voted = page.waitForResponse((r) => /\/items\/[^/]+\/pairwise\/submit\/$/.test(new URL(r.url()).pathname)
          && r.request().method() === 'POST', { timeout: UI_READY });
        await page.getByRole('button', { name: vote.choice, exact: true }).click();
        expect((await voted).ok()).toBe(true);
      }
    });

    await test.step('API + storage: one vote for each pair, both completed', async () => {
      const { pairs, overall } = await results();
      expect(overall).toMatchObject({ total_votes: 2, tallies: { A: 1, B: 0, tie: 1 },
        win_rates: { A: 0.5, B: 0, tie: 0.5 } });
      expect(pairs.map((pair) => ({ first: pair.source_a.source_id, status: pair.status, tallies: pair.tallies }))
        .sort((a, b) => rowIds.indexOf(a.first) - rowIds.indexOf(b.first))).toEqual([
        { first: rowIds[0], status: 'completed', tallies: { A: 1, B: 0, tie: 0 } },
        { first: rowIds[2], status: 'completed', tallies: { A: 0, B: 0, tie: 1 } },
      ]);
      expect(await probe.pg(
        `SELECT vote.choice, vote.comment FROM model_hub_pairwiseannotation vote
           JOIN model_hub_queueitem item ON item.id = vote.queue_item_id
          WHERE item.queue_id = $1 AND NOT vote.deleted ORDER BY vote.choice`, [queueId]))
        .toEqual([{ choice: 'A', comment: reason }, { choice: 'tie', comment: '' }]);
    });

    await test.step('UI: the Analytics tab shows who wins', async () => {
      await page.goto(`${QUEUES_PAGE}/${queueId}`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('tab', { name: 'Analytics', exact: true }).click();
      const table = page.getByRole('table', { name: 'Pairwise results', exact: true });
      // The first cell is the row's header, so a row reads: choice, votes, win rate.
      await expect(table.getByRole('row').filter({ hasNot: page.getByRole('columnheader') }))
        .toHaveText([/^A\s*1\s*50%$/, /^B\s*0\s*0%$/, /^Tie\s*1\s*50%$/], { timeout: UI_READY });
    });
  } finally {
    if (queueId) await actor.api.request('delete', `${QUEUES}${queueId}/`);
    await deleteDataset(actor, datasetId);
  }
});
