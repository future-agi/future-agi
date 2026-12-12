export const REGISTRATION_HOST: "registration.e2e-public.test";
export const CATALOG_OAUTH_VENDOR: "E2E Northstar Labs";
export const CATALOG_OAUTH_CA: "/opt/e2e/mcp/ca.pem";
export const DISTINCT_REGISTRATION_ENV: "E2E_MCP_MOCK_DISTINCT_REGISTRATION";

export function catalogOAuthFixture(env?: Record<string, string | undefined>): {
  trust: "trusted" | "untrusted";
  sslCertFile: string;
  overlays: string[];
} | null;

export function catalogOAuthAliasMatches(
  service: string,
  defaultAliases: string[] | null | undefined,
  publicAliases: string[] | null | undefined,
  enabled: boolean,
): boolean;

export interface CatalogOAuthRequestCount {
  method: "GET" | "HEAD" | "POST";
  path: string;
  authority: string;
  count: number;
}

export function validateCatalogOAuthRequestCounts(
  input: unknown,
): CatalogOAuthRequestCount[];
export function catalogOAuthRequestDelta(
  before: CatalogOAuthRequestCount[],
  after: CatalogOAuthRequestCount[],
): CatalogOAuthRequestCount[];

export function connectorFixtureReport(availability?: {
  distinctHosts?: boolean;
  trustedCA?: boolean;
  untrustedCA?: boolean;
  secondMember?: boolean;
}): {
  releaseCheck: "blocked" | "unverified";
  fixtures: Array<{
    id: string;
    owner: string;
    required: boolean;
    available: boolean;
    evidenceType: "unit" | "mock-managed" | "real provider";
    coverage: "blocked" | "unverified" | "run separately" | "pending fixture";
  }>;
};
