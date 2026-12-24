import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { liveRowIds, openDatasetData, WIDE_VIEWPORT } from '../../lib/dataset-grid';
import { columnId, deleteDataset, gridColumnText, readDataset, seedDataset } from '../../lib/dataset-seed';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';

const UI_READY = 60_000;

test('DATA-E2E-211: chosen production traces become rows of a dataset once, and a second import adds nothing', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-211', area: 'datasets',
    userGoal: 'Add two real traces to a dataset as rows, and not get them twice when importing again',
    steps: ['send three traces to an Observe project',
      'open a dataset with one row, click Add rows and choose From production traces',
      'choose the project, traces as the source and all traces instead of failing ones only',
      'tick two of the three traces and add them',
      'open the same window again, tick the same two traces and add them again'],
    backendChecks: ['the dataset holds its old row and one row for each ticked trace, with the input and output of that trace',
      'the trace that was not ticked is not in the dataset',
      'the second import adds no row and changes none'],
    browserChecks: ['the window lists the three traces of the project',
      'the message after each import counts the added and the skipped rows',
      'the table shows the two new inputs next to the old one'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE (15 s) + 10 UI_READY steps (600 s) + headroom.
  test.setTimeout(720_000);
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize(WIDE_VIEWPORT);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-import-${suffix}`;
  const calls = ['refund', 'invoice', 'greeting'].map((topic) => ({
    rootName: `e2e-${topic}-${suffix}`,
    question: `How does the ${topic} work? ${suffix}`,
    response: `The ${topic} works like this. ${suffix}`,
  }));
  const chosen = calls.slice(0, 2);
  const oldRow = { question: `An old question ${suffix}`, response: `An old answer ${suffix}` };
  const { datasetId, rowIds } = await seedDataset(actor, {
    name: `e2e-import-${suffix}`,
    columns: [{ name: 'question', type: 'text' }, { name: 'response', type: 'text' }],
    rows: [oldRow],
  });
  const req = await request.newContext();
  try {
    const traces = await test.step('send three traces', async () => {
      const sent: SeededTrace[] = [];
      for (const call of calls) {
        sent.push(await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, rootName: call.rootName,
          rootAttributes: { 'input.value': call.question, 'output.value': call.response },
          resourceAttributes: { project_type: 'observe' } }));
      }
      for (const trace of sent) {
        await expect.poll(async () => (await probe.ch<{ n: string }>(
          'SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}', { t: trace.traceId }))[0].n,
        POLL.SPAN_VISIBLE).toBe(String(trace.spanIds.length));
      }
      return sent;
    });
    const before = await readDataset(actor, datasetId);

    const importChosen = async (message: string) => {
      await page.getByTestId('add-rows-button').click();
      // DatasetOptions.jsx: the whole card is the button, so its name also carries the subtitle.
      await page.getByRole('button', { name: /^From production traces/ }).click();
      await expect(page.getByRole('heading', { name: 'From production', exact: true })).toBeVisible({ timeout: UI_READY });
      await page.getByLabel('Project', { exact: true }).click();
      await page.getByRole('option', { name: projectName, exact: true }).click();
      await page.getByLabel('Source', { exact: true }).click();
      await page.getByRole('option', { name: 'Traces', exact: true }).click();
      await page.getByRole('checkbox', { name: 'Failing evaluations only', exact: true }).uncheck();
      // One checkbox per trace, named after its root span.
      const listed = page.getByRole('checkbox', { name: new RegExp(`^e2e-.*-${suffix} · `) });
      await expect(listed).toHaveCount(calls.length, { timeout: UI_READY });
      for (const [index, call] of chosen.entries()) {
        await page.getByRole('checkbox', { name: `${call.rootName} · ${traces[index].spanIds[0]}`, exact: true }).check();
      }
      await page.getByRole('button', { name: /^Add 2\b/ }).click();
      await expect(page.getByText(message, { exact: true })).toBeVisible({ timeout: UI_READY });
    };

    await test.step('add two of the three traces', async () => {
      await openDatasetData(page, datasetId);
      await importChosen('2 added, 0 skipped (already imported).');
    });

    const after = await test.step('API: the old row, then the two chosen traces', async () => {
      const stored = await readDataset(actor, datasetId);
      expect(stored.columns.map((column) => column.name)).toEqual(before.columns.map((column) => column.name));
      expect(stored.rows[0]).toEqual({ id: rowIds[0], cells: oldRow });
      const added = stored.rows.slice(1).map((row) => row.cells);
      const byQuestion = (a: Record<string, string | null>, b: Record<string, string | null>) =>
        String(a.question).localeCompare(String(b.question));
      expect([...added].sort(byQuestion))
        .toEqual(chosen.map(({ question, response }) => ({ question, response })).sort(byQuestion));
      return stored;
    });

    await test.step('UI: the table shows the new rows', () =>
      expect.poll(() => gridColumnText(page, columnId(after, 'question')), { timeout: UI_READY })
        .toEqual([oldRow.question, ...chosen.map((call) => call.question)].sort()));

    await test.step('importing the same traces again adds nothing', async () => {
      await openDatasetData(page, datasetId);
      await importChosen('0 added, 2 skipped (already imported).');
      expect(await liveRowIds(probe, datasetId)).toEqual(after.rows.map((row) => row.id).sort());
      expect((await readDataset(actor, datasetId)).rows).toEqual(after.rows);
    });
  } finally {
    await req.dispose();
    await deleteDataset(actor, datasetId);
  }
});
