import { expect, type Page } from '@playwright/test';
import { FULL_SET, type ShotVariant } from './walk-shots';

// paths.dashboard.gateway.integrations and ConnectorCatalogAlias (dashboard.jsx).
export const CONNECTORS = '/dashboard/gateway/connectors';
export const CONNECTORS_ALIAS = '/dashboard/gateway/integrations';
export const MCP_STATUS = '/agentcc/gateways/default/mcp-status/';
export const WALK_LAYOUTS = FULL_SET;

export async function setConnectorLayout(page: Page, { viewport, theme }: ShotVariant) {
  await page.setViewportSize(viewport === '390' ? { width: 390, height: 844 } : { width: 1440, height: 900 });
  await page.emulateMedia({ colorScheme: theme });
}

// IntegrationsGrid uses a narrow semantic list instead of AG Grid on phones.
export function connectorRow(page: Page, appId: string) {
  return page.getByTestId('integrations-grid').locator(`.ag-row[row-id="${appId}"], [data-catalog-row="${appId}"]`);
}

export function connectorRowFocus(page: Page, appId: string) {
  return connectorRow(page, appId).locator(`[col-id="app"], button[data-catalog-app="${appId}"]`);
}

// IntegrationsFilterBar's MUI selects render their listboxes in a portal.
export async function openConnectorMenu(page: Page, name: 'Availability' | 'Auth') {
  await page.getByRole('combobox', { name, exact: true }).press('Enter');
  const menu = page.getByRole('listbox');
  await expect(menu).toBeVisible();
  return menu;
}

// A stored server/grant is not a Connected result (IntegrationsSection.jsx).
export async function browseFromEmptyConnected(page: Page) {
  const connected = page.getByRole('button', { name: 'Connected (0)', exact: true });
  await connected.click();
  await expect(connected).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('heading', { name: 'No confirmed connections', exact: true })).toBeVisible();
  await expect(page.getByTestId('integrations-grid')).toHaveCount(0);
  return page.getByRole('button', { name: 'Browse all apps', exact: true });
}

// Match catalogSignInReleased: upstream OAuth alone does not release the callback.
export const oauthReleased = (features: Record<string, boolean> | undefined) =>
  features?.upstream_oauth === true && features.connector_oauth_callback_v2 === true;
