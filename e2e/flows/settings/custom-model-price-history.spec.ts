import { test, expect } from '../../lib/mock-model-fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

// routes/sections/dashboard.jsx settingsRoute "ai-providers".
const PAGE = '/dashboard/settings/ai-providers';
// src/utils/axios.js endpoints.settings.customModal.customModelPrices.
const prices = (id: string) => `/model-hub/custom_models/${id}/prices/`;

interface Price {
  id: string;
  effective_from: string;
  input_token_cost: number;
  output_token_cost: number;
  cache_read_token_cost: number | null;
  cache_write_token_cost: number | null;
  reasoning_token_cost: number | null;
}
interface PriceList { status: boolean; result: Price[] }
interface PriceRefusal { status: boolean; message: string }

test('SET-E2E-014: a custom model keeps an effective-dated price history and a scheduled price leaves the current price alone', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-014', area: 'settings',
    userGoal: 'Open a custom model\'s Edit prices dialog in AI Providers, see the price it was created with, schedule a new price for next year, and keep paying the current price until then',
    steps: [
      'register a custom model for an isolated organization',
      'read its price history and try a backdated price without late_spans_only',
      'open AI Providers, choose Custom model and open Edit prices',
      'see the creation price In effect in the Price history table',
      'add a price effective next January 1 and see it listed as Scheduled',
    ],
    backendChecks: [
      'GET /model-hub/custom_models/<id>/prices/ lists one price, the model\'s creation price',
      'POST /model-hub/custom_models/<id>/prices/ refuses a past effective_from without late_spans_only (400) and stores nothing',
      'after the UI adds the scheduled price the history has two rows in effective_from order and the model\'s own input/output columns are unchanged',
    ],
  }),
}, async ({ page, actor, mockModel, probe }) => {
  test.setTimeout(240_000);
  const scheduledYear = new Date().getFullYear() + 1;
  const columns = () => probe.pg<{ input_token_cost: number; output_token_cost: number }>(
    'SELECT input_token_cost, output_token_cost FROM model_hub_customaimodel WHERE id=$1', [mockModel.id]);
  const before = await columns();

  await test.step('API: the creation price is the only price', async () => {
    const history = await actor.api.get<PriceList>(prices(mockModel.id));
    expect(history.result).toHaveLength(1);
    expect(history.result[0]).toMatchObject({
      input_token_cost: before[0].input_token_cost,
      output_token_cost: before[0].output_token_cost,
      cache_read_token_cost: null,
      cache_write_token_cost: null,
      reasoning_token_cost: null,
    });
  });

  await test.step('API: a backdated price needs late_spans_only', async () => {
    const refused = await actor.api.request<PriceRefusal>('post', prices(mockModel.id), {
      data: { effective_from: '2026-01-01T00:00:00Z', input_token_cost: 1, output_token_cost: 4 },
    });
    expect(refused.status).toBe(400);
    expect(JSON.stringify(refused.body)).toContain('late_spans_only');
    const history = await actor.api.get<PriceList>(prices(mockModel.id));
    expect(history.result).toHaveLength(1);
  });

  await test.step('UI: Edit prices shows the history and adds a scheduled price', async () => {
    await page.goto(PAGE, { waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: /^Custom model \(\d+\)$/ }).click();
    await page.getByRole('button', { name: 'Edit prices' }).first().click();
    const table = page.getByRole('table', { name: 'Price history' });
    await ui(table.getByRole('row')).toHaveCount(2); // header + the creation price
    await ui(table.getByText('In effect', { exact: true })).toBeVisible();

    const form = page.getByRole('form', { name: 'Add price' });
    await form.getByLabel('Effective from').fill(`${scheduledYear}-01-01T00:00`);
    await form.getByLabel('Input per 1M tokens').fill('1');
    await form.getByLabel('Output per 1M tokens').fill('4');
    const added = page.waitForResponse(response =>
      new URL(response.url()).pathname.endsWith(prices(mockModel.id)) && response.request().method() === 'POST',
    { timeout: UI_READY });
    await form.getByRole('button', { name: 'Add price' }).click();
    expect((await added).status()).toBe(200);
    await ui(table.getByRole('row')).toHaveCount(3);
    await ui(table.getByText('Scheduled', { exact: true })).toBeVisible();
    await ui(table.getByText('In effect', { exact: true })).toBeVisible();
  });

  await test.step('API + DB: two prices in order, current columns unchanged', async () => {
    const history = await actor.api.get<PriceList>(prices(mockModel.id));
    expect(history.result).toHaveLength(2);
    expect(history.result[1]).toMatchObject({ input_token_cost: 1, output_token_cost: 4 });
    expect(new Date(history.result[1].effective_from).getFullYear()).toBeGreaterThanOrEqual(scheduledYear - 1);
    expect(Date.parse(history.result[0].effective_from)).toBeLessThan(Date.parse(history.result[1].effective_from));
    const rows = await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM model_hub_customaimodelprice WHERE custom_model_id=$1', [mockModel.id]);
    expect(rows[0].n).toBe('2');
    expect(await columns()).toEqual(before);
  });
});
