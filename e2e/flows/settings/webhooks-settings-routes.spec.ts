import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned from futureagi/integrations/views/destinations.py and futureagi/webhooks/urls.py.
const DESTINATIONS_PATH = '/integrations/destinations/';
const WEBHOOKS_ENDPOINTS_PATH = '/webhooks/endpoints/';
const UI_READY = 60_000;

interface DestinationsEnvelope {
  status: boolean;
  result: {
    destinations: Array<{ kind: string; id: string; name: string }>;
    webhooks: {
      available: boolean;
      reasons: string[];
      can_view: boolean;
      can_manage: boolean;
      can_admin: boolean;
      org_admin: boolean;
      workspace_id: string | null;
    };
  };
}

interface EndpointCreatedEnvelope {
  status: boolean;
  result: {
    endpoint: {
      id: string;
      name: string;
      url_host: string;
    };
    secret: string;
  };
}

interface StoredEndpointRow {
  id: string;
  name: string;
  organization_id: string;
  url_host: string;
  deleted: boolean;
}

test(
  'SET-E2E-019: Settings Integrations shows the Webhooks section and opens endpoint pages on org and workspace routes',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SET-E2E-019',
      area: 'settings',
      userGoal:
        'An organization admin sees the Webhooks section on Settings > Integrations, creates a webhook endpoint, and opens its detail page from both the organization and workspace settings routes.',
      steps: [
        'verify GET /integrations/destinations/ reports webhooks available and manageable',
        'open /dashboard/settings/integrations and confirm the Webhooks section is visible',
        'create a webhook through the Add webhook dialog and verify the signing secret dialog opens once',
        'open the created webhook from the org Integrations table at /dashboard/settings/integrations/webhooks/:endpointId',
        'open /dashboard/settings/workspace/:workspaceId/integrations and navigate to /dashboard/settings/workspace/:workspaceId/integrations/webhooks/:endpointId',
        'delete the webhook endpoint cleanly and verify deletion in Postgres',
      ],
      backendChecks: [
        'GET /integrations/destinations/ returns 200 with webhooks.available=true, webhooks.can_view=true, and webhooks.can_manage=true',
        'POST /webhooks/endpoints/ returns 201 and persists the row in webhooks_endpoint for the actor organization',
        'DELETE /webhooks/endpoints/:endpointId/ marks the row deleted=true in webhooks_endpoint',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(240_000);
    page.setDefaultTimeout(UI_READY);

    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const name = `e2e-webhook-${suffix}`;
    const url = `https://hooks.example.com/futureagi-${suffix}`;
    let endpointId: string | null = null;
    let deleted = false;

    try {
      await test.step('API: destination registry reports webhooks available', async () => {
        const registry = await actor.api.request<DestinationsEnvelope>(
          'get',
          DESTINATIONS_PATH,
        );
        expect(registry.status).toBe(200);
        expect(registry.body.status).toBe(true);
        expect(registry.body.result.webhooks.available).toBe(true);
        expect(registry.body.result.webhooks.can_view).toBe(true);
        expect(registry.body.result.webhooks.can_manage).toBe(true);
      });

      await test.step('UI: Settings > Integrations shows Webhooks and creates an endpoint', async () => {
        await page.goto('/dashboard/settings/integrations', {
          waitUntil: 'domcontentloaded',
        });

        await expect(
          page.getByRole('heading', { name: 'Webhooks', exact: true }),
        ).toBeVisible({ timeout: UI_READY });

        await page
          .getByRole('button', { name: 'Add webhook', exact: true })
          .click();

        const addDialog = page.getByRole('dialog', { name: 'Add webhook' });
        await expect(addDialog).toBeVisible({ timeout: UI_READY });

        await addDialog.getByRole('textbox', { name: /^Name/ }).fill(name);
        await addDialog
          .getByRole('textbox', { name: /^Endpoint URL/ })
          .fill(url);
        await addDialog
          .getByRole('checkbox', { name: 'A new version is committed' })
          .check();

        const creating = page.waitForResponse(
          (res) =>
            new URL(res.url()).pathname.endsWith(WEBHOOKS_ENDPOINTS_PATH) &&
            res.request().method() === 'POST',
          { timeout: UI_READY },
        );
        await addDialog.getByRole('button', { name: 'Save', exact: true }).click();
        const createRes = await creating;
        expect(createRes.status()).toBe(201);

        const created = (await createRes.json()) as EndpointCreatedEnvelope;
        expect(created.status).toBe(true);
        endpointId = created.result.endpoint.id;
        expect(endpointId).toBeTruthy();
        expect(created.result.secret).toMatch(/^whsec_/);

        const secretDialog = page.getByRole('dialog', {
          name: `${name} is ready`,
        });
        await expect(secretDialog).toBeVisible({ timeout: UI_READY });
        await expect(
          secretDialog.getByRole('textbox', {
            name: 'Signing secret',
            exact: true,
          }),
        ).toHaveValue(created.result.secret);
        await secretDialog
          .getByRole('button', { name: 'Done', exact: true })
          .click();
        await expect(secretDialog).toBeHidden({ timeout: UI_READY });
      });

      await test.step('PG: created endpoint is persisted in webhooks_endpoint', async () => {
        const stored = await probe.pg<StoredEndpointRow>(
          'SELECT id, name, organization_id, url_host, deleted FROM webhooks_endpoint WHERE id = $1',
          [endpointId],
        );
        expect(stored).toEqual([
          expect.objectContaining({
            id: endpointId,
            name,
            organization_id: actor.organizationId,
            url_host: 'hooks.example.com',
            deleted: false,
          }),
        ]);
      });

      await test.step('UI: org webhook endpoint route opens from Integrations table', async () => {
        const table = page.getByRole('table', { name: 'Webhooks' });
        await expect(table.getByText(name, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await table.getByText(name, { exact: true }).click();

        await expect(page).toHaveURL(
          new RegExp(`/dashboard/settings/integrations/webhooks/${endpointId}$`),
          { timeout: UI_READY },
        );
        await expect(
          page.getByRole('heading', { level: 1, name, exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(page.getByText('hooks.example.com').first()).toBeVisible({
          timeout: UI_READY,
        });
        await expect(
          page.getByRole('link', { name: '← Integrations' }),
        ).toHaveAttribute('href', '/dashboard/settings/integrations');
      });

      await test.step('UI: workspace Integrations and workspace webhook endpoint route open cleanly', async () => {
        const wsIntegrations = `/dashboard/settings/workspace/${actor.workspaceId}/integrations`;
        await page.goto(wsIntegrations, { waitUntil: 'domcontentloaded' });

        await expect(
          page.getByRole('heading', { name: 'Webhooks', exact: true }),
        ).toBeVisible({ timeout: UI_READY });

        const wsTable = page.getByRole('table', { name: 'Webhooks' });
        await expect(wsTable.getByText(name, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await wsTable.getByText(name, { exact: true }).click();

        await expect(page).toHaveURL(
          new RegExp(
            `/dashboard/settings/workspace/${actor.workspaceId}/integrations/webhooks/${endpointId}$`,
          ),
          { timeout: UI_READY },
        );
        await expect(
          page.getByRole('heading', { level: 1, name, exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          page.getByRole('link', { name: '← Integrations' }),
        ).toHaveAttribute('href', wsIntegrations);
      });

      await test.step('API + PG: delete endpoint cleanly', async () => {
        const delRes = await actor.api.request(
          'delete',
          `${WEBHOOKS_ENDPOINTS_PATH}${endpointId}/`,
        );
        expect(delRes.status).toBe(200);
        deleted = true;

        const stored = await probe.pg<StoredEndpointRow>(
          'SELECT id, name, organization_id, url_host, deleted FROM webhooks_endpoint WHERE id = $1',
          [endpointId],
        );
        expect(stored).toEqual([
          expect.objectContaining({
            id: endpointId,
            deleted: true,
          }),
        ]);
      });
    } finally {
      if (endpointId && !deleted) {
        await actor.api
          .request('delete', `${WEBHOOKS_ENDPOINTS_PATH}${endpointId}/`)
          .catch(() => {});
      }
    }
  },
);
