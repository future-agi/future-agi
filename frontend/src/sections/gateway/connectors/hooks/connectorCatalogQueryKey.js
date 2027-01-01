// Shared React Query key for the gateway connector catalog. Kept in a
// leaf module so shell consumers (e.g. CommandPalette) can read cached
// apps without importing useConnectorCatalog or generated tool catalogs.
export const CATALOG_QUERY_KEY = ["gateway-connector-catalog"];
