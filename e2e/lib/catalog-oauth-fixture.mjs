// The two OME catalog fixture runs use one isolated mock and its generated
// leaf/CA. Only the app's effective trust differs between the runs.
export const REGISTRATION_HOST = "registration.e2e-public.test";
export const CATALOG_OAUTH_VENDOR = "E2E Northstar Labs";
export const CATALOG_OAUTH_CA = "/opt/e2e/mcp/ca.pem";
export const DISTINCT_REGISTRATION_ENV = "E2E_MCP_MOCK_DISTINCT_REGISTRATION";
const overlay = "e2e/stack/mcp-mock/compose.catalog-oauth.yml";
const untrustedOverlay =
  "e2e/stack/mcp-mock/compose.catalog-oauth-untrusted.yml";

export function catalogOAuthFixture(env = process.env) {
  const trust = env.E2E_CATALOG_OAUTH_FIXTURE;
  if (trust === undefined) return null;
  if (trust !== "trusted" && trust !== "untrusted") {
    throw new Error(
      "STOP: catalog OAuth fixture trust variant is unrecognized",
    );
  }
  if (env.E2E_STACK !== "standalone") {
    throw new Error("STOP: catalog OAuth fixture requires Standalone");
  }
  if (
    env.E2E_GATEWAY_PROFILE !== "mcp" ||
    env.E2E_PROFILE === "cloud-mode" ||
    !["mcp-upstream", "W08"].includes(env.E2E_MCP_SUBFEATURE_SELECTION)
  ) {
    throw new Error(
      "STOP: catalog OAuth fixture requires mcp and the mcp-upstream selection",
    );
  }
  return {
    trust,
    sslCertFile: trust === "trusted" ? CATALOG_OAUTH_CA : "",
    overlays: trust === "trusted" ? [overlay] : [overlay, untrustedOverlay],
  };
}

export function catalogOAuthAliasMatches(
  service,
  defaultAliases,
  publicAliases,
  enabled,
) {
  return (
    !defaultAliases?.includes(REGISTRATION_HOST) &&
    Boolean(publicAliases?.includes(REGISTRATION_HOST)) ===
      (enabled && service === "mcp-mock")
  );
}

// Availability is supplied by the caller; fixture definitions and unit checks
// alone cannot report managed walks as passed. This projection has no I/O.
export function connectorFixtureReport({
  distinctHosts,
  trustedCA,
  untrustedCA,
  secondMember,
} = {}) {
  const fixture = (id, owner, available) => ({
    id,
    owner,
    required: true,
    available: available === true,
    evidenceType: "mock-managed",
    coverage: available === true ? "unverified" : "blocked",
  });
  const fixtures = [
    fixture("distinctHosts", "Gateway mock maintainer", distinctHosts),
    fixture(
      "privateCA",
      "Backend OAuth maintainer",
      trustedCA === true && untrustedCA === true,
    ),
    fixture("secondMember", "E2E harness maintainer", secondMember),
    {
      id: "fixtureSelfTests",
      owner: "E2E harness / Gateway mock maintainers",
      required: false,
      available: true,
      evidenceType: "unit",
      coverage: "run separately",
    },
    ...[
      "calendly",
      "basecamp",
      "providerPrivateCA",
      "providerDistinctHosts",
    ].map((id) => ({
      id,
      owner: "QA sandbox owner",
      required: false,
      available: false,
      evidenceType: "real provider",
      coverage: "pending fixture",
    })),
  ];
  return {
    releaseCheck: fixtures.some((row) => row.required && !row.available)
      ? "blocked"
      : "unverified",
    fixtures,
  };
}

const paths = new Map([
  ["/.well-known/oauth-protected-resource", ["GET", "HEAD"]],
  ["/.well-known/oauth-protected-resource/mcp", ["GET", "HEAD"]],
  ["/.well-known/oauth-authorization-server", ["GET", "HEAD"]],
  ["/register", ["POST"]],
  ["/token", ["POST"]],
]);
const authorities = [
  "mcp.e2e-public.test:8443",
  `${REGISTRATION_HOST}:8443`,
  "other",
];
const requestKey = ({ method, path, authority }) =>
  `${method} ${path} ${authority}`;

export function validateCatalogOAuthRequestCounts(rows) {
  if (!Array.isArray(rows))
    throw new Error("invalid mock OAuth request counts");
  const seen = new Set();
  for (const row of rows) {
    if (
      !row ||
      Object.keys(row).length !== 4 ||
      !paths.get(row.path)?.includes(row.method) ||
      !authorities.includes(row.authority) ||
      !Number.isSafeInteger(row.count) ||
      row.count < 1 ||
      seen.has(requestKey(row))
    ) {
      throw new Error("invalid mock OAuth request counts");
    }
    seen.add(requestKey(row));
  }
  return rows;
}

export function catalogOAuthRequestDelta(before, after) {
  const previous = new Map(
    validateCatalogOAuthRequestCounts(before).map((row) => [
      requestKey(row),
      row.count,
    ]),
  );
  const diff = [];
  for (const row of validateCatalogOAuthRequestCounts(after)) {
    const key = requestKey(row);
    const count = row.count - (previous.get(key) ?? 0);
    if (count < 0) throw new Error("mock OAuth request counts moved backwards");
    if (count > 0) diff.push({ ...row, count });
    previous.delete(key);
  }
  if (previous.size > 0)
    throw new Error("mock OAuth request counts moved backwards");
  return diff;
}
