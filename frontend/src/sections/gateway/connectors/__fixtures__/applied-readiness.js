import { recordAppliedCatalogAdd } from "../hooks/useAppliedCatalogReadiness";

// A saved catalog row is not proof of a connection. Seed the separate,
// scoped add receipt in tests that need a confirmed key or no-key method.
export function seedAppliedReadiness(
  client,
  app,
  { orgId, gatewayId = "gw-1", version },
) {
  const server = app.servers[0];
  const provider = app.providers.find(({ id }) => id === server.provider);
  recordAppliedCatalogAdd(
    client,
    { orgId, gatewayId, appId: app.id, providerId: provider.id },
    {
      app: app.id,
      provider: provider.id,
      server_id: server.server_id,
      catalog_ref: server.catalog_ref,
      credential: provider.credential,
      gateway_synced: true,
      mcp_enabled: true,
      version,
    },
  );
}
