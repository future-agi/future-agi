// Defaults target the managed futureagi-e2e stack (bin/e2e). Attach mode
// overrides all of these via E2E_* env vars — including E2E_CH_URL/E2E_PG_URL,
// which storage-lane assertions need to reach the attached stack's stores.
export const E2E = {
  appUrl: process.env.E2E_APP_URL ?? 'http://localhost:3100',
  // The managed stack's https app origin (e2e/stack/attachments/Caddyfile):
  // attachment media sessions and playback are same-origin and https only.
  attachmentsAppUrl: process.env.E2E_ATTACHMENTS_APP_URL ?? 'https://localhost:23443',
  apiUrl: process.env.E2E_API_URL ?? 'http://localhost:8100',
  collectorUrl: process.env.E2E_COLLECTOR_URL ?? 'http://localhost:24318',
  gatewayUrl: process.env.E2E_GATEWAY_URL ?? 'http://localhost:28090',
  // Generated per stack by bin/e2e (the gateway refuses published defaults).
  gatewayAdminToken: process.env.E2E_GATEWAY_ADMIN_TOKEN ?? process.env.AGENTCC_ADMIN_TOKEN ?? '',
  gatewayInternalKey: process.env.E2E_GATEWAY_INTERNAL_KEY ?? process.env.AGENTCC_INTERNAL_API_KEY ?? '',
  linkCanaryUrl: process.env.E2E_LINK_CANARY_URL ?? 'http://127.0.0.1:28082',
  linkWorkerCanaryUrl: process.env.E2E_LINK_WORKER_CANARY_URL ?? 'http://127.0.0.1:28083',
  googleMockUrl: process.env.E2E_GOOGLE_MOCK_URL ?? 'https://localhost:28443',
  slackMockUrl: process.env.E2E_SLACK_MOCK_URL ?? 'http://localhost:28081',
  daytonaMockUrl: process.env.E2E_DAYTONA_MOCK_URL ?? 'http://localhost:28084',
  readingRouteUrl: process.env.E2E_READING_ROUTE_URL ?? 'http://localhost:28086',
  chUrl: process.env.E2E_CH_URL ?? 'http://localhost:28123',
  chDatabase: process.env.E2E_CH_DB ?? 'default',
  // The managed stacks' CH_PASSWORD (e2e/stack/*.env), for user `default`.
  chPassword: process.env.E2E_CH_PASSWORD ?? 'e2e-clickhouse-password',
  // Catalog storage may live on a separate server/database in attach mode.
  catalogChUrl: process.env.E2E_CATALOG_CH_URL ?? process.env.E2E_CH_URL ?? 'http://localhost:28123',
  catalogChDatabase: process.env.E2E_CATALOG_CH_DB ?? 'property_catalog',
  pgUrl: process.env.E2E_PG_URL ?? 'postgresql://futureagi:futureagi@localhost:25432/futureagi',
} as const;
