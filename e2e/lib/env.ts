import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

function loadDistributedStackEnv(): Record<string, string> {
  const stack = process.env.E2E_STACK ?? 'distributed';
  if (stack !== 'distributed') return {};
  const envPath = fileURLToPath(new URL('../stack/e2e.env', import.meta.url));
  if (!existsSync(envPath)) return {};
  const values: Record<string, string> = {};
  for (const rawLine of readFileSync(envPath, 'utf8').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const separator = line.indexOf('=');
    if (separator <= 0) continue;
    const key = line.slice(0, separator).trim();
    const value = line.slice(separator + 1).trim();
    if (key) values[key] = value;
  }
  return values;
}

const distributedEnv = loadDistributedStackEnv();
const stackPort = (key: string, fallback: string): string =>
  distributedEnv[key] || fallback;

// Defaults target the managed E2E stack (bin/e2e), reading distributed host
// ports from e2e/stack/e2e.env when E2E_STACK is unset or "distributed".
// Attach mode overrides all of these via E2E_* env vars.
export const E2E = {
  appUrl: process.env.E2E_APP_URL ?? `http://localhost:${stackPort('FRONTEND_PORT', '3100')}`,
  // The managed stack's https app origin (e2e/stack/attachments/Caddyfile):
  // attachment media sessions and playback are same-origin and https only.
  attachmentsAppUrl:
    process.env.E2E_ATTACHMENTS_APP_URL ??
    `https://localhost:${stackPort('E2E_ATTACHMENTS_PORT', '23443')}`,
  apiUrl: process.env.E2E_API_URL ?? `http://localhost:${stackPort('BACKEND_PORT', '8100')}`,
  collectorUrl:
    process.env.E2E_COLLECTOR_URL ??
    `http://localhost:${stackPort('FI_COLLECTOR_OTLP_HTTP_PORT', '24318')}`,
  gatewayUrl:
    process.env.E2E_GATEWAY_URL ??
    `http://localhost:${stackPort('AGENTCC_GATEWAY_PORT', '28090')}`,
  // Generated per stack by bin/e2e (the gateway refuses published defaults).
  gatewayAdminToken: process.env.E2E_GATEWAY_ADMIN_TOKEN ?? process.env.AGENTCC_ADMIN_TOKEN ?? '',
  gatewayInternalKey: process.env.E2E_GATEWAY_INTERNAL_KEY ?? process.env.AGENTCC_INTERNAL_API_KEY ?? '',
  linkCanaryUrl:
    process.env.E2E_LINK_CANARY_URL ??
    `http://127.0.0.1:${stackPort('E2E_LINK_CANARY_PORT', '28082')}`,
  linkWorkerCanaryUrl:
    process.env.E2E_LINK_WORKER_CANARY_URL ??
    `http://127.0.0.1:${stackPort('E2E_LINK_WORKER_CANARY_PORT', '28083')}`,
  googleMockUrl:
    process.env.E2E_GOOGLE_MOCK_URL ??
    `https://localhost:${stackPort('E2E_MOCK_GOOGLE_PORT', '28443')}`,
  slackMockUrl:
    process.env.E2E_SLACK_MOCK_URL ??
    `http://localhost:${stackPort('E2E_MOCK_SLACK_PORT', '28081')}`,
  daytonaMockUrl:
    process.env.E2E_DAYTONA_MOCK_URL ??
    `http://localhost:${stackPort('E2E_MOCK_DAYTONA_PORT', '28084')}`,
  chUrl: process.env.E2E_CH_URL ?? `http://localhost:${stackPort('CH_HTTP_PORT', '28123')}`,
  chDatabase: process.env.E2E_CH_DB ?? 'default',
  // The managed stacks' CH_PASSWORD (e2e/stack/*.env), for user `default`.
  chPassword: process.env.E2E_CH_PASSWORD ?? (distributedEnv.CH_PASSWORD || 'e2e-clickhouse-password'),
  // Catalog storage may live on a separate server/database in attach mode.
  catalogChUrl:
    process.env.E2E_CATALOG_CH_URL ??
    process.env.E2E_CH_URL ??
    `http://localhost:${stackPort('CH_HTTP_PORT', '28123')}`,
  catalogChDatabase: process.env.E2E_CATALOG_CH_DB ?? 'property_catalog',
  pgUrl:
    process.env.E2E_PG_URL ??
    `postgresql://futureagi:futureagi@localhost:${stackPort('PG_PORT', '25432')}/futureagi`,
} as const;
