import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// Route and body: GetHuggingFaceDatasetListView (model_hub/views/develop_dataset.py),
// HuggingFaceDatasetListRequestSerializer / HuggingFaceDatasetListItemSerializer
// (model_hub/serializers/contracts.py), ordering in model_hub/services/huggingface_catalog.py.
const LIST = '/model-hub/datasets/huggingface/list/';
// Controls: frontend/src/sections/huggingface/HuggingFaceView.jsx. No launch-gate bypass.
const PAGE = '/dashboard/huggingface';
// The Hub stand-in (flows/datasets/huggingface-standin.py) answers this search with
// three synthetic cards in a fixed Hub order. Nothing here reaches the real Hub.
const MIX = 'e2e-curated-mix';
const TOGGLE = 'Curated benchmarks first';
// README: five short browser steps x 60s + 120s API/PG headroom = 420s.
const UI_READY = 60_000;

type Card = { id: string; curated: boolean; license: string | null };
type ListBody = { status: boolean; result: {
  message: string; total_datasets: number;
  datasets: (Card & { name: string; downloads: number; likes: number; author: string | null })[];
} };

const PLAIN_FIRST: Card = { id: 'fixture/mix-plain-first', curated: false, license: null };
const BENCHMARK: Card = { id: 'fixture/mix-benchmark', curated: true, license: 'mit' };
const PLAIN_LAST: Card = { id: 'fixture/mix-plain-last', curated: false, license: 'cc-by-4.0' };
const HUB_ORDER = [PLAIN_FIRST, BENCHMARK, PLAIN_LAST];
const CURATED_ORDER = [BENCHMARK, PLAIN_FIRST, PLAIN_LAST];

// The required flow id is the task's test-title naming exception.
test('DSX-WALK-IN-15: Rank benchmark datasets first on a Hugging Face results page without carrying the choice to another organization', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-IN-15', area: 'dsx-walks',
    userGoal: 'See benchmark-tagged Hugging Face datasets first, with their licences, without changing what another organization sees',
    steps: [
      'read the stand-in catalog page through the API in each organization, with and without curated ordering',
      'search the Hugging Face catalog in the browser and read the cards in Hub order',
      'turn on Curated benchmarks first and read the benchmark card first with its licence',
      'open the same search as organization B and read Hub order with the toggle off',
      'refuse malformed ordering requests and verify that browsing wrote no datasets',
    ],
    backendChecks: [
      'both organizations get the exact three cards, curated flags and licences, in Hub order by default and benchmark first with curated_first',
      'each browser POST carries the toggle state as curated_first and returns the exact order the cards show',
      'an unknown request field and a non-boolean curated_first return 400',
      'Postgres dataset counts for both organizations are unchanged by browsing',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(420_000);
  const a = scopes.ownerA, b = scopes.ownerB;
  const cardsOf = (body: ListBody) => body.result.datasets.map(({ id, curated, license }) => ({ id, curated, license }));
  // Table: model_hub/models/develop_dataset.py Dataset. Read-only count per organization.
  const datasetCounts = async () => probe.pg<{ organization_id: string; n: number }>(
    `SELECT o.id AS organization_id, count(d.id)::int AS n
       FROM unnest($1::uuid[]) AS o(id) LEFT JOIN model_hub_dataset d ON d.organization_id = o.id
      GROUP BY o.id ORDER BY o.id`, [[a.organizationId, b.organizationId]]);
  const before = await datasetCounts();
  await testInfo.attach('dataset-counts-before', { contentType: 'application/json', body: JSON.stringify(before) });

  for (const [who, actor] of [['A', a], ['B', b]] as const) {
    for (const [curated, expected] of [[undefined, HUB_ORDER], [false, HUB_ORDER], [true, CURATED_ORDER]] as const) {
      const body = { search_query: MIX, filter_params: {}, ...(curated === undefined ? {} : { curated_first: curated }) };
      const read = await scopes.send<ListBody>(actor, 'POST', LIST, body);
      expect(read.status, `${who} curated_first=${curated}`).toBe(200);
      expect(read.body.status).toBe(true);
      expect(read.body.result.total_datasets).toBe(3);
      expect(cardsOf(read.body), `${who} curated_first=${curated}`).toEqual(expected);
    }
  }
  for (const body of [
    { search_query: MIX, filter_params: {}, curatedFirst: true },
    { search_query: MIX, filter_params: {}, curated_first: 'maybe' },
  ]) {
    const refused = await scopes.send(a, 'POST', LIST, body);
    expect(refused.status, JSON.stringify(body)).toBe(400);
  }

  const openSearch = async (actor: typeof a) => {
    const context = await scopes.openContext(browser, actor);
    await context.route('**/*', route => ['localhost', '127.0.0.1'].includes(new URL(route.request().url()).hostname)
      ? route.continue() : route.abort('blockedbyclient'));
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    page.setDefaultNavigationTimeout(UI_READY);
    return { context, page };
  };
  const listResponse = (page: import('@playwright/test').Page, curated: boolean) =>
    page.waitForResponse(response => new URL(response.url()).pathname === LIST
      && response.request().method() === 'POST'
      && response.request().postDataJSON()?.search_query === MIX
      && response.request().postDataJSON()?.curated_first === curated, { timeout: UI_READY });
  const ui = expect.configure({ timeout: UI_READY });
  const assertCards = async (page: import('@playwright/test').Page, expected: Card[]) => {
    const cards = page.getByTestId('hf-item');
    await ui(cards).toHaveCount(expected.length);
    for (const [i, card] of expected.entries()) {
      const item = cards.nth(i);
      await ui(item).toHaveAttribute('data-repo', card.id);
      await ui(item.getByText('Benchmark', { exact: true })).toHaveCount(card.curated ? 1 : 0);
      await ui(item.getByText(/^licence /)).toHaveText(card.license ? [`licence ${card.license}`] : []);
    }
  };
  const search = async (page: import('@playwright/test').Page) => {
    await page.goto(PAGE, { waitUntil: 'domcontentloaded' });
    const hubOrder = listResponse(page, false);
    await page.getByPlaceholder('Search', { exact: true }).fill(MIX);
    const response = await hubOrder;
    expect(response.status()).toBe(200);
    expect(cardsOf(await response.json() as ListBody)).toEqual(HUB_ORDER);
    await ui(page.getByText('Total Datasets : 3', { exact: true })).toBeVisible();
    await assertCards(page, HUB_ORDER);
  };

  const owner = await openSearch(a);
  try {
    const page = owner.page;
    await test.step('Search the catalog in Hub order', async () => {
      await search(page);
      await ui(page.getByRole('checkbox', { name: TOGGLE, exact: true })).not.toBeChecked();
    }, { timeout: UI_READY * 2 });
    await test.step('Rank benchmarks first', async () => {
      const curated = listResponse(page, true);
      await page.getByRole('checkbox', { name: TOGGLE, exact: true }).check();
      const response = await curated;
      expect(response.status()).toBe(200);
      const body = await response.json() as ListBody;
      expect(cardsOf(body)).toEqual(CURATED_ORDER);
      expect(response.request().postDataJSON()?.filter_params?.page_number).toBe(0);
      await ui(page.getByRole('checkbox', { name: TOGGLE, exact: true })).toBeChecked();
      await assertCards(page, CURATED_ORDER);
      await testInfo.attach('curated-ui', { contentType: 'application/json',
        body: JSON.stringify(await page.getByTestId('hf-item').evaluateAll(
          items => items.map(item => ({ repo: item.getAttribute('data-repo'), text: item.textContent })))) });
    }, { timeout: UI_READY });
  } finally {
    await owner.context.close();
  }

  const foreign = await openSearch(b);
  try {
    await test.step('Organization B reads Hub order with the toggle off', async () => {
      await search(foreign.page);
      await ui(foreign.page.getByRole('checkbox', { name: TOGGLE, exact: true })).not.toBeChecked();
    }, { timeout: UI_READY * 2 });
  } finally {
    await foreign.context.close();
  }

  const after = await datasetCounts();
  await testInfo.attach('dataset-counts-after', { contentType: 'application/json', body: JSON.stringify(after) });
  expect(after).toEqual(before);
});
