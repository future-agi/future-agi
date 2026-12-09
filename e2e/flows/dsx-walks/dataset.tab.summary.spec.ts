import { randomUUID } from 'node:crypto';
import type { Page, Response } from '@playwright/test';
import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// DRAFT: source-pinned, not browser/managed/fallibility-proven. Requires the real
// dataset.tab.summary surface and entitlement, without launch overrides. The
// intended scope/review/409 contract is model_hub/tests/test_dataset_tab_summary.py;
// backend and frontend implementations must land before this can qualify coverage.
// HumanReviewTab.jsx stat whitespace and Apex's generated legend DOM still need
// first-run confirmation. No judge/human agreement or historical aggregation claim.
// README.md: each bounded browser step gets its own first-paint budget.
const UI_READY = 60_000;
// model_hub serializers/contracts.py; dataset.addBlankRow.spec.ts served seed shape.
const CREATE = '/model-hub/develops/create-dataset-manually/';
// model_hub/tests/test_dataset_tab_summary.py: singular dataset summary routes.
const ENDPOINTS = ['annotation-summary', 'eval-stats', 'run-prompt-stats'] as const;
type Endpoint = typeof ENDPOINTS[number];
const summaryPath = (id: string, endpoint: Endpoint) => `/model-hub/dataset/${id}/${endpoint}/`;
// views/eval_runner.py and tfc/utils/functions.py: exact empty populations, not errors.
const EMPTY_EVALS = { status: true, result: [] };
const EMPTY_PROMPTS = { status: true, result: { avg_tokens: 0, avg_cost: 0, avg_time: 0, prompts: [] } };

type Table = { result: { table: { row_id: string }[]; column_config: { id: string; name: string }[] } };
type DatasetSeed = { id: string; name: string; columnId: string; rows: string[]; markers: string[] };
type Label = { label_id: string; label_name: string; type: string; count_records: number;
  graph_data: Record<string, number> };
type Review = { total_rows: number; reviewed_rows: number; annotators: number };
type Summary = { status: boolean; result: { review: Review; labels: Label[];
  annotators: { user_id: string; annotations: number }[]; judge_agreement: unknown } };
type ScoreTuple = { id: string; dataset_row_id: string; label_id: string; annotator_id: string;
  source_type: string; score_source: string; value: { selected: string[] };
  organization_id: string; workspace_id: string };
type ScoreResponse = { result: { id: string; source_type: string; source_id: string;
  label_id: string; value: { selected: string[] }; score_source: string; annotator: string } };
type Version = { id: string; number: number };
const byId = <T extends { id: string }>(rows: T[]) => [...rows].sort((a, b) => a.id.localeCompare(b.id));
const byUser = <T extends { user_id: string }>(rows: T[]) =>
  [...rows].sort((a, b) => a.user_id.localeCompare(b.user_id));

function assertSummary(body: Summary, labelId: string, labelName: string, review: Review,
  records: number, distribution: Record<string, number>, annotators: { user_id: string; annotations: number }[]) {
  expect(body.status).toBe(true);
  expect(body.result.review).toEqual(review);
  // Exact entire label set and distribution; no substring/membership-only checks.
  expect(body.result.labels.map(({ label_id, label_name, type, count_records, graph_data }) =>
    ({ label_id, label_name, type, count_records, graph_data }))).toEqual([
    { label_id: labelId, label_name: labelName, type: 'categorical', count_records: records, graph_data: distribution },
  ]);
  // annotation_summary_service.py::_annotator_performance uses user_id / annotations.
  expect(byUser(body.result.annotators.map(({ user_id, annotations }) => ({ user_id, annotations }))))
    .toEqual(byUser(annotators));
  // Intended response explicitly reports unavailable, not fabricated judge evidence.
  expect(body.result.judge_agreement).toBeNull();
}

async function assertHumanUI(page: Page, labelName: string, split: boolean) {
  const ui = expect.configure({ timeout: UI_READY });
  // HumanReviewTab.jsx: label/value/sub are siblings in Stat's immediate Stack.
  await ui(page.getByText('Reviewed rows', { exact: true }).locator('..'))
    .toHaveText(split ? 'Reviewed rows1 / 2(50%)' : 'Reviewed rows3 / 4(75%)');
  await ui(page.getByText('Reviewers', { exact: true }).locator('..'))
    .toHaveText(split ? 'Reviewers1' : 'Reviewers2');
  // AnnotationChartHeader.jsx -> AnnotationsChartsRenderer.jsx: header then card.
  const card = page.getByText(labelName, { exact: true }).locator('../..');
  await ui(card).toBeVisible();
  // DonutChart.jsx formatter emits category and percentage sibling spans. Apex's
  // generated .apexcharts-legend-text wrapper is an explicit draft runtime assumption.
  await ui(card.locator('.apexcharts-legend-text'))
    .toHaveText(split ? ['Accept100%', 'Reject0%'] : ['Accept75%', 'Reject25%']);
  // The legend assertion above already pins each choice exactly; a bare card-wide
  // getByText('Accept') is ambiguous (header mode value + legend span) in strict mode.
  // annotationChartHeaderkeys.js:18 'Most frequent' <- views/develop_annotations.py:2370
  // max(counts): Accept for {Accept:3,Reject:1} and {Accept:1,Reject:0}.
  // AnnotationChartHeaderItem.jsx:32-46: title and value are sibling Typographies.
  await ui(card.getByText('Most frequent', { exact: true }).locator('..'))
    .toHaveText('Most frequentAccept');
}

test('Read persisted human review totals and label distributions within my dataset', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-RES-61', area: 'dsx-walks',
    userGoal: 'Understand how much of my current dataset people have reviewed, including a selected split, without exposing another organization’s evidence',
    steps: [
      'seed four owned rows, four human categorical scores by two reviewers, a two-row split and a one-row foreign positive control',
      'read exact current Summary evidence and its successful Evals empty state',
      'inspect Human review totals and distributions, select the split and reload its URL state',
      'return to All rows and verify the successful Prompt empty state',
      'refuse historical saved-version summaries and foreign organization/workspace reads, then reread unchanged owned evidence',
    ],
    backendChecks: [
      'Postgres retains the exact dataset scope, live row IDs, input cell markers, human score tuples and split membership before and after reads',
      'current annotation summary has four records, three of four reviewed rows, two reviewers and Accept/Reject proportions 0.75/0.25',
      'selected split has one record, one of two reviewed rows, one reviewer and Accept/Reject proportions 1/0',
      'Evals and Prompt return HTTP 200 and exact empty bodies for current and selected split populations before their visible empty states',
      'B reads its own one-row Reject summary successfully and receives exactly 404 on all three A summary endpoints; A’s other workspace is also denied',
      'both UUID and positive numeric selectors for an existing saved version return 409 with a historical explanation on all three endpoints, with and without the split',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(720_000);
  // Up to ten UI steps × 60s + 90s synchronous API/PG work + 30s headroom.
  // No CDC/Temporal wait: these checks read acknowledged writes in Postgres.
  const ui = expect.configure({ timeout: UI_READY });
  const owner = scopes.ownerA;
  const member = scopes.member;
  const foreign = scopes.ownerB;
  expect(member.organizationId).toBe(owner.organizationId);
  expect(member.workspaceId).toBe(owner.workspaceId);
  expect(member.userId).not.toBe(owner.userId);
  expect(foreign.organizationId).not.toBe(owner.organizationId);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const stem = `e2e-summary-${suffix}`;
  const attachIds = async (name: string, ids: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(ids),
  });
  await attachIds('seeded-scopes-summary', {
    organizationIds: [owner.organizationId, foreign.organizationId],
    workspaceIds: [owner.workspaceId, foreign.workspaceId, scopes.emptyWorkspace.id],
    reviewerIds: [owner.userId, member.userId, foreign.userId],
  });

  async function seedDataset(actor: ScopeActor, name: string, count: number): Promise<DatasetSeed> {
    const created = await scopes.send<{ result: { dataset_id: string } }>(actor, 'POST', CREATE, {
      dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: count, number_of_columns: 1,
      columns: [{ name: 'input', type: 'text', role: 'input' }],
    });
    expect(created.status).toBe(200);
    const id = created.body.result.dataset_id;
    await attachIds(`dataset-${id}`, { datasetId: id });
    const table = await scopes.send<Table>(actor, 'GET', `/model-hub/develops/${id}/get-dataset-table/`,
      undefined, { page_size: 100, current_page_index: 0 });
    expect(table.status).toBe(200);
    expect(table.body.result.table).toHaveLength(count);
    expect(table.body.result.column_config.map(c => c.name)).toEqual(['input']);
    const columnId = table.body.result.column_config[0].id;
    // Assign logical r1..r4 once; subsequent reads compare identities, not row order.
    const rows = table.body.result.table.map(row => row.row_id);
    expect(new Set(rows).size).toBe(count);
    await attachIds(`rows-${id}`, { datasetId: id, columnId, rowIds: rows });
    const markers = rows.map((_, index) => `${name}-row-${index + 1}`);
    for (const [index, rowId] of rows.entries()) {
      // Develop cell update contract: new_value, not a UI form field name.
      const updated = await scopes.send(actor, 'POST', `/model-hub/develops/${id}/update_cell_value/`,
        { row_id: rowId, column_id: columnId, new_value: markers[index] });
      expect(updated.status).toBe(200);
    }
    return { id, name, columnId, rows, markers };
  }
  const a = await seedDataset(owner, `${stem}-a`, 4);
  const b = await seedDataset(foreign, `${stem}-b`, 1);
  async function seedLabel(actor: ScopeActor, name: string) {
    // serializers/develop_annotations.py categorical settings; no auto annotations.
    const label = await scopes.send<{ result: { id: string } }>(actor, 'POST', '/model-hub/annotations-labels/', {
      name, type: 'categorical', settings: { options: [{ label: 'Accept' }, { label: 'Reject' }],
        multi_choice: false, rule_prompt: '', auto_annotate: false, strategy: null }, allow_notes: false,
    });
    expect(label.status).toBe(200);
    await attachIds(`label-${label.body.result.id}`, { labelId: label.body.result.id });
    return label.body.result.id;
  }
  const labelName = `${stem}-quality`;
  const labelA = await seedLabel(owner, labelName);
  const foreignLabelName = `${stem}-foreign-quality`;
  const labelB = await seedLabel(foreign, foreignLabelName);
  async function seedScore(actor: ScopeActor, rowId: string, labelId: string, choice: string): Promise<ScoreTuple> {
    // serializers/scores.py / views/scores.py; default queue is resolved by the API.
    const input = { source_type: 'dataset_row', source_id: rowId, label_id: labelId,
      value: { selected: [choice] }, score_source: 'human', notes: '' };
    const saved = await scopes.send<ScoreResponse>(actor, 'POST', '/model-hub/scores/', input);
    expect(saved.status).toBe(200);
    const score = saved.body.result;
    await attachIds(`score-${score.id}`, { scoreId: score.id, rowId, labelId, reviewerId: actor.userId });
    expect({ source_type: score.source_type, source_id: score.source_id, label_id: score.label_id,
      value: score.value, score_source: score.score_source, annotator: score.annotator }).toEqual({
      source_type: 'dataset_row', source_id: rowId, label_id: labelId,
      value: { selected: [choice] }, score_source: 'human', annotator: actor.userId,
    });
    return { id: score.id, dataset_row_id: rowId, label_id: labelId, annotator_id: actor.userId,
      source_type: 'dataset_row', score_source: 'human', value: { selected: [choice] },
      organization_id: actor.organizationId, workspace_id: actor.workspaceId };
  }
  const expectedA = [
    await seedScore(owner, a.rows[0], labelA, 'Accept'),
    await seedScore(owner, a.rows[1], labelA, 'Accept'),
    await seedScore(member, a.rows[1], labelA, 'Accept'),
    await seedScore(member, a.rows[2], labelA, 'Reject'),
  ];
  const expectedB = [await seedScore(foreign, b.rows[0], labelB, 'Reject')];
  // serializers/dataset_splits.py: lowercase names <=30 chars and explicit membership.
  const splitName = `review-${suffix}`;
  const split = await scopes.send<{ result: { id: string } }>(owner, 'POST', `/model-hub/datasets/${a.id}/splits/`,
    { name: splitName, color: 'info', description: '' });
  expect(split.status).toBe(200);
  const splitId = split.body.result.id;
  await attachIds('seeded-split', { datasetId: a.id, splitId, rowIds: [a.rows[0], a.rows[3]] });
  const membership = await scopes.send(owner, 'POST', `/model-hub/datasets/${a.id}/splits/membership/`,
    { row_ids: [a.rows[0], a.rows[3]], add: [splitId], remove: [] });
  expect(membership.status).toBe(200);
  expect(membership.body).toEqual({ status: true, result: { updated: 2 } });

  // serializers/dataset_versions.py: explicit items return result.id/result.number.
  // Two saved versions make the first unambiguously historical, with real legacy links.
  const items = a.rows.map((rowId, index) => ({ example_id: randomUUID(), legacy_row_id: rowId,
    input: { input: a.markers[index] }, expected: { answer: `${stem}-expected-${index}` } }));
  const versions: Version[] = [];
  for (const revision of [0, 1]) {
    const saved = await scopes.send<{ result: Version }>(owner, 'POST', `/model-hub/datasets/${a.id}/versions/`, {
      description: `${stem}-snapshot-${revision}`, items: items.map((item, index) => ({ ...item,
        expected: { answer: index === 0 && revision === 1 ? `${stem}-changed` : item.expected.answer } })),
    });
    expect(saved.status).toBe(201);
    const { id, number } = saved.body.result;
    expect(id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
    expect(Number.isInteger(number) && number > 0).toBe(true);
    versions.push({ id, number });
    await attachIds(`version-${id}`, { datasetId: a.id, versionId: id, versionNumber: number,
      exampleIds: items.map(item => item.example_id) });
  }
  expect(versions[1].number).toBeGreaterThan(versions[0].number);

  async function assertStorage(dataset: DatasetSeed, actor: ScopeActor, scores: ScoreTuple[]) {
    // models/develop_dataset.py, models/score.py: live PG rows, parameterized reads.
    expect(await probe.pg('SELECT id, organization_id, workspace_id FROM model_hub_dataset WHERE id = $1 AND deleted = false',
      [dataset.id])).toEqual([{ id: dataset.id, organization_id: actor.organizationId, workspace_id: actor.workspaceId }]);
    expect(await probe.pg('SELECT id FROM model_hub_row WHERE dataset_id = $1 AND deleted = false ORDER BY id',
      [dataset.id])).toEqual(dataset.rows.map(id => ({ id })).sort((x, y) => x.id.localeCompare(y.id)));
    expect(await probe.pg('SELECT row_id, column_id, value FROM model_hub_cell WHERE dataset_id = $1 AND column_id = $2 AND deleted = false ORDER BY row_id',
      [dataset.id, dataset.columnId])).toEqual(dataset.rows.map((row_id, index) => ({ row_id,
      column_id: dataset.columnId, value: dataset.markers[index] })).sort((x, y) => x.row_id.localeCompare(y.row_id)));
    const stored = await probe.pg<ScoreTuple>(`SELECT s.id, s.dataset_row_id, s.label_id, s.annotator_id,
      s.source_type, s.score_source, s.value, s.organization_id, s.workspace_id
      FROM model_hub_score s JOIN model_hub_row r ON r.id = s.dataset_row_id
      WHERE r.dataset_id = $1 AND s.deleted = false ORDER BY s.id`, [dataset.id]);
    expect(byId(stored)).toEqual(byId(scores));
  }
  async function assertSplitStorage() {
    // models/dataset_splits.py: exact set across this dataset, not just a count.
    expect(await probe.pg(`SELECT m.split_id, m.row_id FROM model_hub_datasetsplitmembership m
      JOIN model_hub_datasetsplit s ON s.id = m.split_id WHERE s.dataset_id = $1 ORDER BY m.row_id`, [a.id]))
      .toEqual([a.rows[0], a.rows[3]].sort().map(row_id => ({ split_id: splitId, row_id })));
  }
  await assertStorage(a, owner, expectedA);
  await assertStorage(b, foreign, expectedB);
  await assertSplitStorage();

  const currentReview = { total_rows: 4, reviewed_rows: 3, annotators: 2 };
  const splitReview = { total_rows: 2, reviewed_rows: 1, annotators: 1 };
  const assertA = (body: Summary, selected: boolean) => assertSummary(body, labelA, labelName,
    selected ? splitReview : currentReview, selected ? 1 : 4,
    selected ? { Accept: 1, Reject: 0 } : { Accept: 0.75, Reject: 0.25 },
    selected ? [{ user_id: owner.userId, annotations: 1 }] : [
      { user_id: owner.userId, annotations: 2 }, { user_id: member.userId, annotations: 2 },
    ]);
  async function readA(selected: boolean) {
    const response = await scopes.send<Summary>(owner, 'GET', summaryPath(a.id, 'annotation-summary'),
      undefined, selected ? { split_ids: splitId } : {});
    expect(response.status).toBe(200);
    assertA(response.body, selected);
  }
  for (const selected of [false, true]) {
    await readA(selected);
    for (const endpoint of ['eval-stats', 'run-prompt-stats'] as const) {
      const response = await scopes.send(owner, 'GET', summaryPath(a.id, endpoint),
        undefined, selected ? { split_ids: splitId } : {});
      expect(response.status).toBe(200);
      expect(response.body).toEqual(endpoint === 'eval-stats' ? EMPTY_EVALS : EMPTY_PROMPTS);
    }
  }

  const context = await scopes.openContext(browser, owner);
  try {
    // Boundary only: abort external requests, never fulfill/mock product responses.
    const origins = new Set([new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin]);
    await context.route(url => ['http:', 'https:'].includes(url.protocol) && !origins.has(url.origin),
      route => route.abort());
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    page.setDefaultNavigationTimeout(UI_READY);
    const seen: Response[] = [];
    page.on('response', response => {
      if (response.request().method() === 'GET' && ENDPOINTS.some(endpoint =>
        new URL(response.url()).pathname === summaryPath(a.id, endpoint))) seen.push(response);
    });
    async function observed(endpoint: Endpoint, selected: boolean, since: number) {
      const matches = () => seen.slice(since).filter(response => {
        const url = new URL(response.url());
        return url.pathname === summaryPath(a.id, endpoint) &&
          url.searchParams.get('split_ids') === (selected ? splitId : null) && !url.searchParams.has('version');
      });
      // Observe real traffic, including failures, then require 200 separately.
      await expect.poll(() => matches().length, { timeout: UI_READY }).toBeGreaterThan(0);
      const response = matches()[0];
      expect(response.status()).toBe(200);
      expect(Object.fromEntries(new URL(response.url()).searchParams)).toEqual(selected ? { split_ids: splitId } : {});
      return response.json();
    }
    await test.step('Open Summary and require successful current evidence before its Evals empty state', async () => {
      // DevelopDetailView.jsx TabOptions and DatasetSummaryTab.jsx tabOptions.
      await page.goto(`/dashboard/develop/${a.id}`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('tab', { name: 'Summary', exact: true }).click();
      await ui(page).toHaveURL(url => url.searchParams.get('tab') === 'summary');
      expect(await observed('eval-stats', false, 0)).toEqual(EMPTY_EVALS);
      assertA(await observed('annotation-summary', false, 0), false);
      await ui(page.getByText('No evaluations added', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });
    await test.step('Read current Human review counts and exact categorical distribution', async () => {
      await page.getByRole('tab', { name: 'Human review', exact: true }).click();
      await ui(page.getByRole('tab', { name: 'Human review', exact: true })).toHaveAttribute('aria-selected', 'true');
      await ui(page).toHaveURL(url => url.searchParams.get('stab') === 'human');
      await assertHumanUI(page, labelName, false);
    }, { timeout: UI_READY });
    await test.step('Select the two-row split and read its distinct one-row human evidence', async () => {
      const since = seen.length;
      // SplitSelect.jsx keeps its multiselect menu open after toggling.
      await page.getByRole('button', { name: 'Split: All', exact: true }).click();
      await page.getByRole('menuitem').filter({ has: page.getByText(splitName, { exact: true }) }).click();
      await page.keyboard.press('Escape');
      assertA(await observed('annotation-summary', true, since), true);
      await ui(page).toHaveURL(url => url.searchParams.get('ssplit') === splitId);
      await assertHumanUI(page, labelName, true);
    }, { timeout: UI_READY });
    await test.step('Reload and retain the exact split query, sub-tab and human totals', async () => {
      const since = seen.length;
      await page.reload({ waitUntil: 'domcontentloaded' });
      await ui(page).toHaveURL(url => url.searchParams.get('tab') === 'summary' &&
        url.searchParams.get('stab') === 'human' && url.searchParams.get('ssplit') === splitId);
      assertA(await observed('annotation-summary', true, since), true);
      await ui(page.getByRole('tab', { name: 'Human review', exact: true })).toHaveAttribute('aria-selected', 'true');
      await assertHumanUI(page, labelName, true);
    }, { timeout: UI_READY });
    await test.step('Return to All rows without retaining split totals', async () => {
      await page.getByRole('button', { name: `Split: ${splitName}`, exact: true }).click();
      await page.getByRole('menuitem', { name: 'All rows', exact: true }).click();
      await page.keyboard.press('Escape');
      await ui(page).toHaveURL(url => !url.searchParams.has('ssplit'));
      await ui(page.getByRole('button', { name: 'Split: All', exact: true })).toBeVisible();
      await assertHumanUI(page, labelName, false);
    }, { timeout: UI_READY });
    await test.step('Read a successful Prompt response before accepting the empty state', async () => {
      await page.getByRole('tab', { name: 'Prompt', exact: true }).click();
      await ui(page).toHaveURL(url => url.searchParams.get('stab') === 'prompt' && !url.searchParams.has('ssplit'));
      // Reload makes this a fresh browser read even if Prompt was prefetched earlier.
      const since = seen.length;
      await page.reload({ waitUntil: 'domcontentloaded' });
      expect(await observed('run-prompt-stats', false, since)).toEqual(EMPTY_PROMPTS);
      await ui(page.getByRole('tab', { name: 'Prompt', exact: true })).toHaveAttribute('aria-selected', 'true');
      await ui(page.getByText('No prompts added', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });
  } finally {
    await context.close();
  }

  // Positive controls ensure foreign denial cannot pass because every read is broken.
  const ownB = await scopes.send<Summary>(foreign, 'GET', summaryPath(b.id, 'annotation-summary'));
  expect(ownB.status).toBe(200);
  assertSummary(ownB.body, labelB, foreignLabelName, { total_rows: 1, reviewed_rows: 1, annotators: 1 },
    1, { Accept: 0, Reject: 1 }, [{ user_id: foreign.userId, annotations: 1 }]);
  for (const endpoint of ENDPOINTS) {
    if (endpoint !== 'annotation-summary') {
      const own = await scopes.send(foreign, 'GET', summaryPath(b.id, endpoint));
      expect(own.status).toBe(200);
      expect(own.body).toEqual(endpoint === 'eval-stats' ? EMPTY_EVALS : EMPTY_PROMPTS);
    }
    for (const actor of [foreign, scopes.withWorkspace(owner, scopes.emptyWorkspace.id)]) {
      const denied = await scopes.send(actor, 'GET', summaryPath(a.id, endpoint));
      expect(denied.status).toBe(404);
      for (const privateValue of [a.name, labelName, labelA, ...a.markers, ...a.rows]) {
        expect(JSON.stringify(denied.body)).not.toContain(privateValue);
      }
    }
    // test_dataset_tab_summary.py accepts positive number OR UUID; exercise both.
    // No retry without version/split: live evidence is never a historical fallback.
    for (const version of [versions[0].number, versions[0].id]) {
      for (const selected of [false, true]) {
        const refused = await scopes.send(owner, 'GET', summaryPath(a.id, endpoint), undefined,
          { version, ...(selected ? { split_ids: splitId } : {}) });
        expect(refused.status).toBe(409);
        // Exact wording is not finalized; pin the required historical explanation,
        // matching the backend RED contract, rather than inventing an error code.
        expect(JSON.stringify(refused.body).toLowerCase()).toMatch(/histor/);
      }
    }
  }
  await readA(false);
  await readA(true);
  await assertStorage(a, owner, expectedA);
  await assertStorage(b, foreign, expectedB);
  await assertSplitStorage();
});
