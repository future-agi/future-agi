import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;
const STATUS = '/agentcc/managed-models/';
const CATALOG = '/agentcc/managed-models/catalog/';

interface ManagedStatusResponse {
  status: boolean;
  result: { available: boolean; enabled: boolean; balance_usd: number | null };
}

interface ManagedCatalogResponse {
  status: boolean;
  result: {
    available?: boolean;
    providers: unknown[];
    models: unknown[];
    price_card_expiry?: unknown[];
  };
}

test(
  'GW-E2E-032: managed-models status and catalog report a gateway without managed providers as not offered, and the Models page opens Your models',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-032',
      area: 'gateway',
      userGoal:
        'A user on a deployment whose gateway has no managed providers opens the gateway Models page and lands on Your models, with no catalog error, because the backend reports managed models as not offered',
      steps: [
        'read GET /agentcc/managed-models/ as the isolated organization',
        'read GET /agentcc/managed-models/catalog/ as the same organization',
        'open /dashboard/gateway/models and verify the console reads the status and shows Your models',
      ],
      backendChecks: [
        "GET /agentcc/managed-models/ returns 200 with available false, enabled false and a null balance (the gateway's 404 managed_models_disabled answer)",
        'GET /agentcc/managed-models/catalog/ returns 200 with available false and empty providers, models, and price_card_expiry lists',
        'the Models page read of /agentcc/managed-models/ answers 200 and the page shows Your models without "Couldn\'t load the model catalog"',
      ],
    }),
  },
  async ({ page, actor }) => {
    test.setTimeout(180_000);

    const status = await actor.api.request<ManagedStatusResponse>('get', STATUS);
    expect(status.status).toBe(200);
    expect(status.body.result).toEqual({
      available: false,
      enabled: false,
      balance_usd: null,
    });

    const catalog = await actor.api.request<ManagedCatalogResponse>('get', CATALOG);
    expect(catalog.status).toBe(200);
    expect(catalog.body.result).toEqual({
      available: false,
      providers: [],
      models: [],
      price_card_expiry: [],
    });

    const statusRead = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname.endsWith(STATUS) &&
        response.request().method() === 'GET',
      { timeout: UI_READY },
    );
    await page.goto('/dashboard/gateway/models', {
      waitUntil: 'domcontentloaded',
    });
    expect((await statusRead).status()).toBe(200);
    await expect(
      page.getByRole('heading', { level: 1, name: 'Your models' }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(
      page.getByText("Couldn't load the model catalog"),
    ).toHaveCount(0);
  },
);
