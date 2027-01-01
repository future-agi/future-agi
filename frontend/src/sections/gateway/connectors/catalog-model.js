// How the Integrations page reads the connector catalog API: which
// apps a filter keeps, an app's status, its provider, auth type and quality
// badge, and why a tool is blocked. Plain functions over the API's own
// records; the page adds no fact the API did not send, except the tool
// names the bundled catalog lists for an app (app-tools.generated.js).

import { APP_TOOLS } from "./app-tools.generated";
import { serverStartTarget } from "./connect-flow";
import {
  INSTANT_CONNECTOR_SLUGS,
  POPULAR_CONNECTOR_SLUGS,
} from "./task-intents";
import {
  UNREACHABLE_HOST_REASON,
  hasUnreachableHost,
} from "./unreachable-hosts";

// The manifest's eeCategory values (connector-manifest/v1), in page order.
export const CATEGORIES = [
  { id: "productivity", label: "Productivity" },
  { id: "developer", label: "Developer" },
  { id: "communication", label: "Communication" },
  { id: "data", label: "Data" },
  { id: "research", label: "Research" },
];

const CATEGORY_LABELS = {
  ...Object.fromEntries(CATEGORIES.map((category) => [category.id, category.label])),
  ai: "AI",
  hr: "HR",
  crm: "CRM",
  seo: "SEO",
  api: "API",
  bi: "BI",
  devops: "DevOps",
  ecommerce: "E-commerce",
  it: "IT",
  llm: "LLM",
  ml: "ML",
  qa: "QA",
  saas: "SaaS",
  sql: "SQL",
  ui: "UI",
  iam: "IAM",
  erp: "ERP",
  iot: "IoT",
  rpa: "RPA",
  cms: "CMS",
  cx: "CX",
  ipaas: "iPaaS",
  fintech: "FinTech",
  edtech: "EdTech",
  biotech: "BioTech",
  cloud_infra: "Cloud & Infrastructure",
  databases: "Databases & Storage",
  observability: "Observability & Monitoring",
  devtools_testing: "DevTools, CI/CD & QA",
  security_iam: "Security, IAM & Governance",
  payments_billing: "Payments & Billing",
  erp_accounting: "ERP & Accounting",
  legal_compliance: "Legal & Compliance",
  customer_support: "Customer Support & CX",
  social_media: "Social Media & CMS",
  communications: "Communications",
  analytics_bi: "Analytics & BI",
  automation_workflow: "Workflow & Automation",
  hr_recruiting: "HR & Recruiting",
  design_creative: "Design & Creative",
  healthcare_bio: "Healthcare & BioTech",
  logistics_supply: "Logistics & Supply Chain",
  iot_hardware: "IoT & Hardware",
  real_estate_travel: "Real Estate & Travel",
};

// An open category facet such as "issue-tracking" reads "Issue tracking".
export function categoryLabel(id) {
  if (CATEGORY_LABELS[id]) return CATEGORY_LABELS[id];
  const words = String(id || "").replace(/[-_]/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

// Whether a provider card says this deployment serves its sign-in end to
// end (connect.served, connect-flow.js).
export function signInServed(provider) {
  const connect = provider?.connect;
  return (
    Boolean(connect) &&
    typeof connect === "object" &&
    !Array.isArray(connect) &&
    connect.served === true
  );
}

// A provider this page can connect: no credential, one shared key (a bearer
// token or an API key) the admin stores in the vault, or a sign-in the API
// says this deployment serves. The API lists only such providers (its
// plan_for); the page keeps the same rule, so a sign-in provider is never
// offered where its sign-in does not run. A sign-in only the org's own
// OAuth app can serve also needs a console that can store that app
// (`ownAppStorable`: the org's own OAuth client routes).
export function isManagedVendorReady(
  provider,
  { managedInstantEnabled = true } = {},
) {
  if (!isManagedVendorCredential(provider?.credential)) return false;
  if (hasUnreachableHost(provider)) return false;
  if (
    provider?.connect?.served === false ||
    provider?.managed_ready === false ||
    provider?.credential?.managed_ready === false
  ) {
    return false;
  }
  const explicitReady =
    provider?.managed_ready === true ||
    provider?.credential?.managed_ready === true ||
    (provider?.connect?.served === true &&
      provider?.connect?.state === "ready");
  if (!managedInstantEnabled) {
    return provider?.connect?.served === true && explicitReady;
  }
  // Never treat omitted readiness as ready (OME-1440): require an affirmative
  // managed_ready or connect.state === "ready" signal from the backend.
  return explicitReady;
}

function connectable(
  provider,
  ownAppStorable,
  { managedInstantEnabled = true } = {},
) {
  if (hasUnreachableHost(provider)) return false;
  const credential = provider?.credential;
  if (isManagedVendorCredential(credential)) {
    return isManagedVendorReady(provider, { managedInstantEnabled });
  }
  if (credential?.mode === "none") {
    return true;
  }
  if (isSignInCredential(credential)) {
    if (!signInServed(provider)) return false;
    return ownAppStorable || provider.connect.own_app?.required !== true;
  }
  return (
    credential?.mode === "shared" &&
    (credential.kind === "bearer" || credential.kind === "api_key")
  );
}

// The apps the page lists: each with only its connectable providers, and an
// app with none left out unless the org already has a server of it (so it
// can still be seen and disconnected), or the API explicitly marks it not
// available in this release. A held app never offers providers, even from a
// stale payload.
const K2_APP_IDS = new Set([
  "gmail",
  "google-calendar",
  "google-bigquery",
  "microsoft-outlook",
  "microsoft-teams",
  "arcade",
]);
const K2_GROUPS = new Set(["google", "microsoft", "arcade"]);

function k2Provider(app, provider) {
  return (
    provider?.id === "arcade" ||
    (isSignInCredential(provider?.credential) &&
      (K2_APP_IDS.has(app.id) ||
        K2_GROUPS.has(app.group) ||
        K2_GROUPS.has(provider?.connect?.own_app?.client_group)))
  );
}

// The API's one code for a sign-in this release holds: Microsoft's, and a
// Google app's the gateway does not serve. It never says whose sign-in it is.
const SIGN_IN_HOLD = "microsoft_coming_soon";

function signInHeld(provider) {
  return (
    provider?.connect?.served === false &&
    provider.connect.reason === SIGN_IN_HOLD
  );
}

export function connectableApps(
  apps,
  {
    ownAppStorable = false,
    upstreamOAuth = false,
    k2Apps = false,
    oauthSetupOnly = false,
    managedInstantEnabled = true,
  } = {},
) {
  return (apps || [])
    .map((app) => {
      // A policy refusal is browseable, not connectable. Apply visibility
      // first, then preserve its disabled provider and reason for added apps.
      const savedProvider = (provider) =>
        (app.servers || []).some(
          (server) => server.provider === provider.id && server.catalog_ref,
        );
      const visible = (app.providers || []).filter(
        (provider) =>
          (!isSignInCredential(provider.credential) ||
            (upstreamOAuth && (!oauthSetupOnly || savedProvider(provider)))) &&
          (k2Apps || !k2Provider(app, provider)),
      );
      const servers = (app.servers || []).filter((server) => {
        const provider = (app.providers || []).find(
          (item) => item.id === server.provider,
        );
        if (!upstreamOAuth && isSignInServer(server, provider)) return false;
        if (
          !k2Apps &&
          (k2Provider(app, provider) ||
            ((K2_APP_IDS.has(app.id) || K2_GROUPS.has(app.group)) &&
              isSignInServer(server, provider)))
        )
          return false;
        return true;
      });
      // A held provider holds the app only when it has no other provider this
      // page can connect.
      const baseComingSoon =
        app.status === APP_STATUS.COMING_SOON ||
        (visible.some(signInHeld) &&
          !visible.some(
            (provider) =>
              !signInHeld(provider) &&
              connectable(provider, ownAppStorable, { managedInstantEnabled }),
          ));
      const keptProviders = visible
        .filter((provider) =>
          baseComingSoon
            ? signInHeld(provider)
            : (oauthSetupOnly &&
                upstreamOAuth &&
                isSignInCredential(provider.credential) &&
                savedProvider(provider)) ||
              connectable(provider, ownAppStorable, { managedInstantEnabled }),
        )
        .map((provider) =>
          upstreamOAuth ? provider : { ...provider, connect: undefined },
        );
      const allUnreachable =
        !baseComingSoon &&
        visible.length > 0 &&
        keptProviders.length === 0 &&
        servers.length === 0 &&
        visible.every(hasUnreachableHost);
      const allManagedUnready =
        !baseComingSoon &&
        !allUnreachable &&
        visible.length > 0 &&
        keptProviders.length === 0 &&
        servers.length === 0 &&
        visible.every(
          (provider) =>
            isManagedVendorCredential(provider?.credential) ||
            hasUnreachableHost(provider),
        );
      const comingSoon = baseComingSoon || allUnreachable || allManagedUnready;
      const defaultProvider =
        comingSoon
          ? null
          : keptProviders.some((p) => p.id === app.default_provider)
            ? app.default_provider
            : keptProviders[0]?.id ?? null;
      return {
        ...app,
        ...(comingSoon
          ? {
              status: APP_STATUS.COMING_SOON,
              default_provider: null,
              ...(allUnreachable
                ? { unavailable_reason: UNREACHABLE_HOST_REASON }
                : allManagedUnready
                  ? { unavailable_reason: "managed_not_configured" }
                  : {}),
            }
          : { default_provider: defaultProvider }),
        providers: keptProviders,
        servers,
      };
    })
    .filter(
      (app) =>
        app.status === APP_STATUS.COMING_SOON ||
        app.providers.length > 0 ||
        app.servers.length > 0,
    );
}

export const APP_STATUS = {
  CONNECTED: "connected",
  NEEDS_KEY: "needs_key",
  // A sign-in app that is added but has no account the gateway can call it
  // with: not signed in yet, or a sign-in this deployment does not serve.
  NOT_CONNECTED: "not_connected",
  OFF: "off",
  AVAILABLE: "available",
  COMING_SOON: "coming_soon",
};

// A server whose account is a sign-in rather than a stored key: each person
// signs in (credential mode per_user, which only a sign-in has), or the
// provider it was added with signs in.
export function isSignInServer(server, provider) {
  return (
    server?.credential_mode === "per_user" ||
    isSignInCredential(provider?.credential)
  );
}

// The catalog's sign-in kinds: the vault's oauth, and the manifest's own
// names for it.
const SIGN_IN_KINDS = new Set(["oauth", "oauth2", "mcp_oauth"]);

export function isSignInCredential(credential) {
  return SIGN_IN_KINDS.has(credential?.kind);
}

// A platform-managed ("Managed by Future AGI") vendor connector that enables
// in one click with zero user API key.
export function isManagedVendorCredential(credential) {
  return (
    credential?.kind === "managed_vendor" ||
    credential?.managed_by_platform === true
  );
}

// Connected: a server of the org names the app by catalog_ref and the API
// says it is connected (its shared key is in the vault and pushed, or it
// needs none). The API derives `connected` from exactly these servers.
export function isConnected(app) {
  return (app?.servers || []).some(
    (server) => Boolean(server.catalog_ref) && server.connected === true,
  );
}

export function appStatus(app) {
  if (app?.status === APP_STATUS.COMING_SOON) return APP_STATUS.COMING_SOON;
  const servers = app?.servers || [];
  if (!servers.length) return APP_STATUS.AVAILABLE;
  if (isConnected(app)) return APP_STATUS.CONNECTED;
  if (servers.some((server) => server.enabled === false)) return APP_STATUS.OFF;
  const provider = currentProvider(app);
  if (servers.some((server) => isSignInServer(server, provider))) {
    return APP_STATUS.NOT_CONNECTED;
  }
  return APP_STATUS.NEEDS_KEY;
}

// Readiness is separate from inventory, authorization to start, and any
// presentation that still uses the legacy appStatus/isConnected helpers.
export const READINESS_STATUS = {
  ACCOUNT_SAVED: "account_saved",
  CHECKING: "checking_connection",
  UNCONFIRMED: "connection_unconfirmed",
  REAUTH: "needs_new_signin",
  NOT_SIGNED_IN: "not_signed_in",
  UNCHECKED: "sign_in_unchecked",
  SETUP_SAVED: "saved_connection",
  SETUP_ONLY: "setup_saved",
};

export const READINESS_LABELS = {
  [READINESS_STATUS.ACCOUNT_SAVED]: "Account saved",
  [READINESS_STATUS.CHECKING]: "Checking connection",
  [READINESS_STATUS.UNCONFIRMED]: "Connection not confirmed",
  [READINESS_STATUS.REAUTH]: "Needs a new sign-in",
  [READINESS_STATUS.NOT_SIGNED_IN]: "Not signed in",
  [READINESS_STATUS.UNCHECKED]: "Sign-in not checked",
  [READINESS_STATUS.SETUP_SAVED]: "Saved connection",
  [READINESS_STATUS.SETUP_ONLY]: "Setup saved",
};

export const ACCOUNT_ACCESS_UNCHECKED =
  "We haven't checked whether agents can use this account.";

const ASSET_SCOPE = ["orgId", "gatewayId", "serverId", "providerId", "method"];
const GRANT_SCOPE = [
  ...ASSET_SCOPE,
  "viewerId",
  "accountId",
  "grantRevision",
  "routeId",
];
const GATEWAY_BLOCKS = new Set(["gateway_unavailable", "route_unavailable"]);

function methodOf(server, provider) {
  if (isSignInServer(server, provider)) {
    if (server?.credential_mode === "per_user") return "personal_oauth";
    if (server?.credential_mode === "shared") return "shared_oauth";
    return "unknown";
  }
  if (server?.credential_mode === "none") return "no_key";
  if (
    server?.credential_mode === "shared" &&
    provider?.credential?.mode === "shared"
  )
    return "key";
  return "unknown";
}

// A read is evidence only for the caller's current scope. Do not infer any
// part of that scope from the report itself. Expired and partial reports are
// unusable even if they previously passed the check.
function currentProof(proof, scope, fields, now) {
  return (
    Number.isFinite(proof?.validUntil) &&
    proof.validUntil > now &&
    fields.every(
      (key) =>
        scope[key] != null && scope[key] !== "" && scope[key] === proof[key],
    )
  );
}

export function deriveMethodReadiness({
  server,
  provider,
  appName = "this app",
  held = false,
  switchState,
  catalogCurrent = false,
  account,
  accountCurrent = false,
  scope = {},
  live,
  applied,
  keySyncUnconfirmed = false,
  oauthLive = false,
  readinessReleased = true,
  now = Date.now(),
  canManage = false,
  apiBase,
  blocked = false,
} = {}) {
  // A provider card is useful only for the server that actually chose it.
  const matched = server?.provider === provider?.id ? provider : null;
  const method = methodOf(server, matched);
  const personal = method === "personal_oauth";
  const shared = method === "shared_oauth";
  const oauth = personal || shared;
  const keyUnconfirmed = method === "key" && keySyncUnconfirmed;
  const bound = {
    ...scope,
    serverId: server?.server_id,
    providerId: server?.provider,
    method,
  };
  const savedSetup = catalogCurrent && Boolean(server?.catalog_ref);
  // Keep the repair on the same server during readback. Only a current
  // catalog can report Needs key as the visible status below.
  const needsKey = method === "key" && server?.connected === false;
  // A no-key server the catalog reports as not connected is saved setup
  // only; without that report it is a saved connection.
  const setupOnly = method === "no_key" && server?.connected === false;
  const available =
    !held &&
    server?.enabled === true &&
    (oauth ? signInServed(matched) : method !== "unknown");
  const current =
    accountCurrent &&
    Boolean(server?.server_id) &&
    account?.server_id === server.server_id &&
    (personal || (shared && account.scope === "shared"));
  const stored = current && account.status === "active";
  const reauth =
    current && ["needs_reauth", "expired"].includes(account.status);
  const absent = current && [null, "revoked"].includes(account.status);
  const eligible =
    savedSetup &&
    available &&
    switchState === "on" &&
    !blocked &&
    account?.cleanup_pending !== true &&
    server?.start?.state !== "unavailable";
  const currentLive =
    oauth && oauthLive && currentProof(live, bound, GRANT_SCOPE, now)
      ? live
      : null;
  const gatewayBlock =
    oauth &&
    (GATEWAY_BLOCKS.has(currentLive?.state) ||
      GATEWAY_BLOCKS.has(server?.start?.reason) ||
      (current && GATEWAY_BLOCKS.has(account?.start?.reason)));
  const serverUnreachable =
    server?.reachable === false ||
    server?.healthy === false ||
    ["unhealthy", "unreachable", "error", "failed"].includes(server?.health) ||
    ["unhealthy", "unreachable", "error", "failed"].includes(server?.status) ||
    live?.state === "unavailable" ||
    live?.state === "error";
  const appliedProof =
    applied?.state === "applied" &&
    currentProof(applied, bound, [...ASSET_SCOPE, "setupRevision"], now);
  // Require real server-side discovery or live health proof — never treat a
  // static stored `tools` allowlist alone as confirmation that the server is
  // reachable and serving tools.
  const serverDiscovered =
    !serverUnreachable &&
    (live?.state === "ready" ||
      server?.healthy === true ||
      server?.health === "healthy" ||
      server?.status === "healthy" ||
      server?.discovered === true ||
      Boolean(server?.last_discovered_at) ||
      (server?.reachable !== false &&
        Number.isFinite(server?.tool_count) &&
        server.tool_count > 0));
  const confirmed =
    readinessReleased &&
    eligible &&
    !keyUnconfirmed &&
    !gatewayBlock &&
    !serverUnreachable &&
    (oauth
      ? stored &&
        (!personal || account.connected === true) &&
        currentLive?.state === "ready"
      : server?.connected === true && (appliedProof || serverDiscovered));
  const startTarget =
    eligible &&
    oauth &&
    !gatewayBlock &&
    (personal || canManage) &&
    (absent || reauth)
      ? serverStartTarget(server.start_url, server.server_id, apiBase)
      : null;
  let status = READINESS_STATUS.UNCHECKED;
  let detail = null;
  if (held) status = APP_STATUS.COMING_SOON;
  else if (confirmed) status = APP_STATUS.CONNECTED;
  else if (switchState === "off" || server?.enabled === false)
    status = APP_STATUS.OFF;
  else if (keyUnconfirmed || (savedSetup && !oauth && serverUnreachable))
    status = READINESS_STATUS.UNCONFIRMED;
  else if (!oauth) {
    status = !savedSetup
      ? APP_STATUS.AVAILABLE
      : needsKey
        ? APP_STATUS.NEEDS_KEY
        : setupOnly
          ? READINESS_STATUS.SETUP_ONLY
          : READINESS_STATUS.SETUP_SAVED;
  } else if (reauth || (stored && currentLive?.state === "reauth_required")) {
    status = READINESS_STATUS.REAUTH;
  } else if (gatewayBlock || currentLive?.state === "unavailable") {
    status = READINESS_STATUS.UNCONFIRMED;
    if (stored && gatewayBlock) {
      detail = `${shared ? "The organization's" : "Your"} ${appName} account has a saved sign-in, but the gateway can't use it. Ask an admin to check the gateway connection.`;
    }
  } else if (
    readinessReleased &&
    eligible &&
    stored &&
    currentLive?.state === "checking"
  ) {
    status = READINESS_STATUS.CHECKING;
  } else if (stored) {
    status = READINESS_STATUS.ACCOUNT_SAVED;
    detail = ACCOUNT_ACCESS_UNCHECKED;
  } else if (absent) status = READINESS_STATUS.NOT_SIGNED_IN;
  return {
    method,
    savedSetup,
    stored,
    available,
    confirmed,
    keyUnconfirmed,
    needsKey,
    canStart: Boolean(startTarget),
    canList: Boolean(personal && stored && eligible && !gatewayBlock),
    startTarget,
    status,
    detail,
  };
}

export function deriveAppReadiness(
  app,
  {
    orgId,
    gatewayId,
    viewerId,
    ownAccounts,
    ownAccountsCurrent = false,
    evidenceFor,
    ...inputs
  } = {},
) {
  const held = app?.status === APP_STATUS.COMING_SOON;
  const methods = (app?.servers || []).map((server) => {
    const provider = (app?.providers || []).find(
      (item) => item.id === server.provider,
    );
    const evidence = evidenceFor?.(server) || {};
    return {
      server,
      ...deriveMethodReadiness({
        ...inputs,
        held,
        appName: app?.name,
        server,
        provider,
        account:
          evidence.account ??
          ownAccounts?.find((row) => row.server_id === server.server_id),
        accountCurrent: evidence.accountCurrent ?? ownAccountsCurrent,
        live: evidence.live,
        applied: evidence.applied,
        keySyncUnconfirmed: evidence.keySyncUnconfirmed,
        scope: { ...evidence.scope, orgId, gatewayId, viewerId },
        blocked: inputs.blocked || evidence.blocked,
      }),
    };
  });
  const primary = methods.find((method) => method.confirmed) || methods[0];
  return {
    methods,
    primary,
    available:
      !held &&
      (methods.length
        ? methods.some((method) => method.available)
        : Boolean(app?.providers?.length)),
    confirmed: methods.some((method) => method.confirmed),
    status: held
      ? APP_STATUS.COMING_SOON
      : primary?.status || APP_STATUS.AVAILABLE,
  };
}

// The provider the app is shown with: the one the org added, else the
// catalog's default, else the first one the org can add. Null when the org
// added a provider the catalog no longer offers.
export function currentProvider(app) {
  if (app?.status === APP_STATUS.COMING_SOON) return null;
  const providers = app?.providers || [];
  const server = app?.servers?.[0];
  if (server) {
    return (
      providers.find((provider) => provider.id === server.provider) || null
    );
  }
  return (
    providers.find((provider) => provider.id === app.default_provider) ||
    providers[0] ||
    null
  );
}

// The vendor's own label for the surface a provider uses (the manifest's
// vendorStatus: ga, preview, beta or unknown), as a plain fact. GA says
// nothing a reader needs, so it gives null; so does no provider.
const VENDOR_STATUS_TEXT = {
  preview: "Preview",
  beta: "Beta",
  unknown: "Not stated by the vendor",
};

export function vendorStatusText(provider) {
  const label = provider?.vendor_status;
  if (!label || label === "ga") return null;
  return VENDOR_STATUS_TEXT[label] || label;
}

// One vocabulary for how an app connects, in the filter, the rows and the
// drawer: a key of any kind is an "API key", an account is "Sign in", and an
// app that is not built yet is "Coming soon".
export const AUTH_TYPES = {
  managed_vendor: "Instant Managed",
  oauth: "Sign in",
  byo_oauth: "Bring Your Own OAuth App",
  api_key: "API key",
  none: "No key",
};

export const COMING_SOON = "Coming soon";

export function authType(credential) {
  if (isManagedVendorCredential(credential)) return "managed_vendor";
  if (!credential || credential.mode === "none") return "none";
  if (isSignInCredential(credential)) return "oauth";
  return "api_key";
}

// The one plain label of how an app connects (AUTH_TYPES), wherever the page
// names it: "Sign in" for any sign-in kind, "API key" for any key (an API
// key, a token or a personal access token), never the catalog's own name for
// it ("OAuth account", "MCP token"). How the key is sent is help text
// (placementText), never part of the label.
export function authName(credential) {
  return AUTH_TYPES[authType(credential)];
}

// Why an app is held, in plain words. The catalog's own code for the hold is
// read from the app, a provider's connect card or a server's start, and never
// shown; a code this page does not know reads the general line.
const HELD_REASONS = {
  microsoft_coming_soon:
    "Microsoft sign-in is not open in this deployment yet.",
  google_coming_soon: "Google sign-in is not open in this deployment yet.",
  [UNREACHABLE_HOST_REASON]:
    "This app's upstream endpoint is currently unreachable.",
  rest_runtime_not_configured:
    "This app requires the deployment's connectors runtime, which is not configured yet.",
  managed_not_configured:
    "This managed connector requires platform-managed credentials that are not configured on this deployment.",
};
const HELD_REASON_GENERAL = "This app's connection is not finished yet.";

// Which account provider's sign-in a held app waits for, by its catalog group.
const HELD_GATES = {
  google: { code: "google_coming_soon", account: "Google" },
  microsoft: { code: "microsoft_coming_soon", account: "Microsoft" },
};

// What each held app does, and the apps on this page that do the same job
// today, in the order they are offered. Only an alternative this page lists
// as connectable is ever named.
const HELD_APPS = {
  gmail: { job: "read and send email", instead: ["agentmail", "resend"] },
  "google-calendar": {
    job: "read and book calendar events",
    instead: ["cal", "calendly"],
  },
  "google-meet": { job: "set up video meetings", instead: ["zoom", "webex"] },
  "google-drive": { job: "find and share files", instead: ["dropbox", "box"] },
  "google-docs": {
    job: "read and write documents",
    instead: ["notion", "coda"],
  },
  "google-sheets": {
    job: "read and update spreadsheets",
    instead: ["airtable"],
  },
  "google-slides": { job: "read and edit presentations", instead: [] },
  "google-tasks": { job: "track to-dos", instead: ["todoist", "ticktick"] },
  "google-analytics": {
    job: "read site and product analytics",
    instead: ["posthog", "amplitude"],
  },
  "google-bigquery": {
    job: "query your data warehouse",
    instead: ["snowflake", "databricks"],
  },
  "google-maps": { job: "look up places and routes", instead: ["mapbox"] },
  "microsoft-outlook": {
    job: "read and send email and calendar events",
    instead: ["agentmail", "calendly"],
  },
  "microsoft-teams": {
    job: "post and read team chat",
    instead: ["slack", "zoom"],
  },
  "microsoft-excel": {
    job: "read and update spreadsheets",
    instead: ["airtable"],
  },
  "microsoft-onedrive": {
    job: "find and share files",
    instead: ["dropbox", "box"],
  },
  "microsoft-sharepoint": {
    job: "find and share team files",
    instead: ["box", "notion"],
  },
  "microsoft-azure": { job: "manage cloud resources", instead: [] },
  "microsoft-entra-id": { job: "manage users and groups", instead: [] },
};

const REST_RUNTIME_FALLBACK_APPS = new Set([
  "okta",
  "jira",
  "confluence",
]);

export const CONNECTORS_RUNTIME_DOCS_URL =
  "https://docs.futureagi.com/docs/command-center/features/connectors";

export function isRestRuntimeUnconfigured(app) {
  if (!app) return false;
  const reasons = [
    app?.unavailable_reason,
    app?.reason,
    ...(app?.providers || []).flatMap((provider) => [
      provider?.connect?.reason,
      provider?.unavailable_reason,
      provider?.reason,
    ]),
    ...(app?.servers || []).flatMap((server) => [
      server?.start?.reason,
      server?.unavailable_reason,
      server?.reason,
    ]),
  ];
  if (reasons.includes("rest_runtime_not_configured")) return true;
  if (app?.rest_runtime_required === true) return true;
  if (app?.runtime === "rest" || app?.connect_kind === "rest") return true;
  const id = String(app?.id || "").toLowerCase();
  return app?.auth_kind === null && REST_RUNTIME_FALLBACK_APPS.has(id);
}

function heldCodes(app) {
  return [
    app?.unavailable_reason,
    app?.reason,
    ...(app?.providers || []).flatMap((provider) => [
      provider?.connect?.reason,
      provider?.unavailable_reason,
      provider?.reason,
    ]),
    ...(app?.servers || []).flatMap((server) => [
      server?.start?.reason,
      server?.unavailable_reason,
      server?.reason,
    ]),
  ];
}

// The account provider whose sign-in holds an app: its catalog group, whether
// or not its card carries a code. For an app in no such group that reports the
// shared hold code, its id says whose sign-in it is; the code never does.
function heldGate(app) {
  const own = HELD_GATES[app?.group];
  if (own) return own;
  if (!heldCodes(app).includes(SIGN_IN_HOLD)) return null;
  const id = String(app?.id || "").toLowerCase();
  if (id === "gmail" || id.startsWith("google-")) return HELD_GATES.google;
  if (id.startsWith("microsoft-")) return HELD_GATES.microsoft;
  return null;
}

export function heldReason(app) {
  const code = heldCodes(app).find(
    (value) => value !== SIGN_IN_HOLD && HELD_REASONS[value],
  );
  const gated = heldGate(app)?.code;
  if (code || gated) return HELD_REASONS[code || gated];
  if (isRestRuntimeUnconfigured(app)) {
    return HELD_REASONS.rest_runtime_not_configured;
  }
  return ownHeldReason(app) || HELD_REASON_GENERAL;
}

// Why any other held app is held, from how its default provider connects
// (the API's auth_kind), in words that name the app. An app the API says
// nothing about reads the general line.
function ownHeldReason(app) {
  const name = app?.name;
  if (!name || !app || !("auth_kind" in app)) return null;
  switch (app.auth_kind) {
    case "oauth_dcr":
    case "oauth_client_needed":
      return `${name} sign-in is not open in this deployment yet.`;
    case "api_key":
      return `This deployment cannot send ${name}'s key the way ${name} needs yet.`;
    case "none":
      return `${name} cannot be connected from this deployment yet.`;
    case null:
      if (app?.local_only === true || app?.transport === "stdio") {
        return `${name} runs only as a local setup on your own machine, which this deployment cannot connect.`;
      }
      return `${name} requires a connector runtime or provider to be configured on this deployment.`;
    default:
      return null;
  }
}

// What a person can do now about one held app, in plain words: the app's own
// job, the apps on this page (`apps`, the listed catalog) that do that job
// and can be connected today, and who can open the app itself. Returns
// { text, instead: [{ id, name }] } with `text` a full sentence that never
// repeats another held app's wording, or null for an app that is not held.
export function isOAuthNotBuiltApp(app) {
  if (!app) return false;
  if (
    app.oauth_readiness === "oauth_not_built" ||
    app.unavailable_reason === "oauth_not_built" ||
    app.unavailable_reason === "connector_oauth_not_built"
  ) {
    return true;
  }
  return false;
}

export function heldBadgeLabel(app) {
  if (isRestRuntimeUnconfigured(app)) {
    return "Requires connectors runtime";
  }
  if (isOAuthNotBuiltApp(app)) {
    return "Not available yet";
  }
  return "Not available in this release";
}

export function heldNextStep(app, apps = [], { canManage = true } = {}) {
  if (appStatus(app) !== APP_STATUS.COMING_SOON) return null;
  const known = HELD_APPS[app.id];
  const gate = heldGate(app);
  const restRuntimeHeld = isRestRuntimeUnconfigured(app);
  const listed = new Map((apps || []).map((item) => [item.id, item]));
  const instead = (known?.instead || [])
    .map((id) => listed.get(id))
    .filter(
      (item) =>
        item &&
        appStatus(item) !== APP_STATUS.COMING_SOON &&
        (item.providers?.length || item.servers?.length),
    )
    .map((item) => ({ id: item.id, name: item.name }));
  const opener = restRuntimeHeld
    ? canManage
      ? "configure the connectors runtime by setting AGENTCC_CONNECTORS_RUNTIME_URL"
      : "ask whoever runs this deployment to configure the connectors runtime"
    : gate
      ? `ask whoever runs this deployment to open ${gate.account} sign-in`
      : `ask whoever runs this deployment when ${app.name} opens`;
  const docsUrl =
    restRuntimeHeld && canManage ? CONNECTORS_RUNTIME_DOCS_URL : null;
  const job = known?.job;
  if (!instead.length) {
    return {
      text: job
        ? `To ${job} with ${app.name}, ${opener}.`
        : `To use ${app.name}, ${opener}.`,
      instead,
      ...(docsUrl ? { docsUrl } : {}),
    };
  }
  const names = instead.map((item) => item.name).join(" or ");
  return {
    text: canManage
      ? `To ${job} now, connect ${names} instead, or ${opener}.`
      : restRuntimeHeld
        ? `To ${job} now, an Owner or Admin can connect ${names} instead, or ${opener}.`
        : `To ${job} now, an Owner or Admin can connect ${names} instead.`,
    instead,
    ...(docsUrl ? { docsUrl } : {}),
  };
}

// The same label as authName, under the name the connect form imports.
export const authLabel = authName;

// Where the gateway puts the key on each call, as the catalog declares it;
// for a sign-in, whose account the gateway calls the app as.
export function placementText(credential) {
  const type = authType(credential);
  if (type === "managed_vendor") return "No API key needed · Managed MCP";
  if (type === "none") return "No key needed";
  if (type === "oauth") {
    return credential.mode === "per_user"
      ? "Each person signs in with their own account"
      : "One account for the organization, signed in by an Owner or Admin";
  }
  if (credential.in === "query") {
    return `Sent in the ${credential.name} query parameter`;
  }
  if (credential.in === "url_variable") return "Sent in the server URL";
  if (credential.kind === "bearer") return "Sent as a bearer token";
  return `Sent in the ${credential.header_name || credential.name} header`;
}

// The app's docs link, when it is one: a docs address that is the app's MCP
// endpoint is the server's URL, not documentation. Null without an https
// address.
function sameAddress(a, b) {
  const trim = (value) =>
    String(value || "")
      .trim()
      .replace(/\/+$/, "")
      .toLowerCase();
  return Boolean(trim(a)) && trim(a) === trim(b);
}

export function appDocs(app) {
  const url = app?.docs_url;
  if (typeof url !== "string" || !url.startsWith("https://")) return null;
  const endpoint = (app.providers || []).some((provider) =>
    sameAddress(provider?.url_template, url),
  );
  return { url, endpoint };
}

// Credential help can point to a key page or to instructions. A link the
// catalog also uses as the app's docs should say so, not promise a key page.
export function credentialHelpLink(app, credential) {
  const url = credential?.help_url;
  if (typeof url !== "string" || !url.startsWith("https://")) return null;
  const docs = appDocs(app);
  const isDocs = sameAddress(url, docs?.url);
  return isDocs && docs.endpoint ? null : { url, isDocs };
}

// The options of "Connect with", each read the same way only once: its
// plain auth label and how it connects. Where two providers read the same
// (Linear's two sign-ins, each person with their own account), the one in
// use is kept, else the catalog's default, else the first; the order stays
// the catalog's. Two keys sent differently stay two options.
export function connectChoices(providers, current, defaultId) {
  const list = providers || [];
  const kept = new Map();
  for (const provider of list) {
    const label = `${authLabel(provider?.credential)} · ${placementText(provider?.credential)}`;
    const held = kept.get(label);
    if (
      !held ||
      (held.id !== current?.id &&
        (provider.id === current?.id ||
          (held.id !== defaultId && provider.id === defaultId)))
    ) {
      kept.set(label, provider);
    }
  }
  const chosen = new Set(kept.values());
  return list.filter((provider) => chosen.has(provider));
}

// The options of "Connect with" in the order the form lists them: the one
// the form preselects (the catalog's default, else the first) first, then
// the rest in the catalog's order. The order does not follow a later pick,
// so the options never move under the pointer.
export function choicesInOrder(choices, defaultId) {
  const list = choices || [];
  const first = list.find((provider) => provider.id === defaultId) || list[0];
  return first
    ? [first, ...list.filter((provider) => provider !== first)]
    : list;
}

// The auth types an app offers, in its connect form's order: an added app
// only the one it was added with, a held app none.
export function appAuthTypes(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return [];
  const provider = currentProvider(app);
  const offered = app.servers?.length
    ? provider
      ? [provider]
      : []
    : choicesInOrder(
        connectChoices(app.providers, provider, app.default_provider),
        app.default_provider,
      );
  return [...new Set(offered.map((card) => authType(card?.credential)))];
}

// How an app connects in plain words, on its row: "API key", "Sign in", or
// every way it offers in its connect form's order ("API key or sign-in").
const AUTH_TYPES_IN_A_LIST = {
  managed_vendor: "instant managed",
  api_key: "API key",
  oauth: "sign-in",
  none: "no key",
};
export function appAuthText(app) {
  const types = appAuthTypes(app);
  if (types.length < 2) return types.length ? AUTH_TYPES[types[0]] : "";
  const words = types.map((type) => AUTH_TYPES_IN_A_LIST[type]);
  const first = words[0].charAt(0).toUpperCase() + words[0].slice(1);
  return [first, ...words.slice(1)].join(" or ");
}

export function isManagedInstantApp(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return false;
  if (app.instant === false) return false;
  if (Array.isArray(app.providers)) {
    return app.providers.some((provider) => isManagedVendorReady(provider));
  }
  if (app.one_click_mode === "no_auth") return false;
  if (app.one_click_mode === "instant" || app.instant === true) return true;
  if (app.supports_managed_instant === false) return false;
  if (app.supports_managed_instant === true) return true;
  if (Array.isArray(app.auth_modes) && app.auth_modes.includes("managed_vendor")) {
    return true;
  }
  return false;
}

const VALID_ONE_CLICK_MODES = new Set([
  "instant",
  "no_auth",
  "oauth_platform",
  "oauth_dcr",
]);

function providerNeedsRequiredInput(provider) {
  if (!provider || typeof provider !== "object") return false;
  const vars = Array.isArray(provider.url_variables)
    ? provider.url_variables
    : [];
  if (vars.some((v) => v && v.default == null)) return true;
  const parts = Array.isArray(provider.credential?.customer_parts)
    ? provider.credential.customer_parts
    : [];
  return parts.length > 0;
}

function providersSupportOneClickMode(providers, mode) {
  if (!Array.isArray(providers)) return true;
  if (providers.length === 0) return false;
  if (mode === "instant") {
    return providers.some((provider) => isManagedVendorReady(provider));
  }
  if (mode === "no_auth") {
    return providers.some(
      (provider) =>
        !hasUnreachableHost(provider) &&
        provider?.credential?.mode === "none" &&
        !isManagedVendorCredential(provider?.credential),
    );
  }
  if (mode === "oauth_platform" || mode === "oauth_dcr") {
    return providers.some((provider) => isOneClickOAuthProvider(provider));
  }
  return false;
}

// Returns the app's 1-click quick-connect mode:
//   "instant" | "no_auth" | "oauth_platform" | "oauth_dcr" | null.
// Respects explicit backend `one_click` / `one_click_mode` metadata first
// (corroborated against surviving connectable providers), and derives cleanly
// for managed-instant and 1-click OAuth providers while never converting
// legacy non-enriched fixtures into unexpected quick-connect calls.
export function appOneClickMode(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return null;
  if (app.one_click === false) return null;

  const explicit =
    typeof app.one_click_mode === "string"
      ? app.one_click_mode.trim().toLowerCase()
      : "";
  if (
    VALID_ONE_CLICK_MODES.has(explicit) &&
    providersSupportOneClickMode(app.providers, explicit)
  ) {
    return explicit;
  }

  if (app.instant === true && !Array.isArray(app.providers)) return "instant";

  const provider = currentProvider(app);
  if (providerNeedsRequiredInput(provider)) return null;

  if (isManagedInstantApp(app)) return "instant";

  if (isOneClickOAuthProvider(provider)) {
    const isDcr =
      provider?.connect?.registration === "dcr" ||
      provider?.credential?.kind === "mcp_oauth";
    return isDcr ? "oauth_dcr" : "oauth_platform";
  }

  if (
    app.one_click === true &&
    provider &&
    authType(provider.credential) === "none"
  ) {
    return "no_auth";
  }

  return null;
}

export function isOneClickApp(app) {
  return appOneClickMode(app) !== null;
}

export function isInstantApp(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return false;
  if (app.instant === false) return false;
  const mode = appOneClickMode(app);
  if (mode === "instant" || mode === "no_auth") return true;
  if (!Array.isArray(app.providers) && app.instant === true) return true;
  return isManagedInstantApp(app);
}

export function hasTriggers(app) {
  if (!app) return false;
  if (app.has_triggers === true) return true;
  if (Array.isArray(app.triggers) && app.triggers.length > 0) return true;
  return (app.providers || []).some(
    (provider) =>
      provider?.has_triggers === true ||
      (Array.isArray(provider?.triggers) && provider.triggers.length > 0),
  );
}

// Whether the app sends events to an address that somebody has to register with
// it. Events the gateway fetches itself (Gmail) need no setup.
export function declaresWebhooks(provider) {
  const events = provider?.triggers?.events;
  return (
    Array.isArray(events) &&
    events.some((event) => event?.delivery === "webhook")
  );
}

const POPULAR_RANK_MAP = new Map(
  POPULAR_CONNECTOR_SLUGS.map((slug, idx) => [slug, idx]),
);
const INSTANT_RANK_MAP = new Map(
  INSTANT_CONNECTOR_SLUGS.map((slug, idx) => [slug, idx]),
);

function catalogRecommendationBucket(app, confirmed) {
  if (confirmed?.(app)) return 0;
  if (app?.status === APP_STATUS.COMING_SOON) return 6;
  const mode = appOneClickMode(app);
  const key = String(app?.canonicalId || app?.id || "").toLowerCase();
  if (mode === "oauth_platform" || mode === "oauth_dcr") {
    return POPULAR_RANK_MAP.has(key) ? 1 : 2;
  }
  if (mode === "instant") return 3;
  if (mode === "no_auth") return 4;
  return 5;
}

export function sortCatalogApps(
  apps,
  sortMode = "az",
  { confirmed = () => false } = {},
) {
  const list = [...(apps || [])];
  if (sortMode === "tools") {
    return list.sort(
      (a, b) =>
        appToolCount(b) - appToolCount(a) ||
        String(a?.name || "").localeCompare(String(b?.name || ""), undefined, {
          sensitivity: "base",
        }),
    );
  }
  if (sortMode === "popular") {
    return list.sort((a, b) => {
      const bucketDiff =
        catalogRecommendationBucket(a, confirmed) -
        catalogRecommendationBucket(b, confirmed);
      if (bucketDiff !== 0) return bucketDiff;
      const aKey = String(a?.canonicalId || a?.id || "").toLowerCase();
      const bKey = String(b?.canonicalId || b?.id || "").toLowerCase();
      const aPop = POPULAR_RANK_MAP.get(aKey) ?? INSTANT_RANK_MAP.get(aKey) ?? 999;
      const bPop = POPULAR_RANK_MAP.get(bKey) ?? INSTANT_RANK_MAP.get(bKey) ?? 999;
      if (aPop !== bPop) return aPop - bPop;
      const toolDiff = appToolCount(b) - appToolCount(a);
      if (toolDiff !== 0) return toolDiff;
      return String(a?.name || "").localeCompare(String(b?.name || ""), undefined, {
        sensitivity: "base",
      });
    });
  }
  return list.sort((a, b) =>
    String(a?.name || "").localeCompare(String(b?.name || ""), undefined, {
      sensitivity: "base",
    }),
  );
}

// Whether an OAuth provider genuinely supports 1-Click OAuth sign-in without
// forcing the org to register and bring its own OAuth client first (OME-1453).
export function isOneClickOAuthProvider(provider) {
  if (!isSignInCredential(provider?.credential)) return false;
  if (hasUnreachableHost(provider)) return false;
  if (
    provider?.oauth_readiness === "oauth_not_built" ||
    provider?.connect?.reason === "oauth_not_built" ||
    provider?.connect?.reason === "connector_oauth_not_built"
  ) {
    return false;
  }
  if (provider?.one_click_ready === false) return false;
  const connect = provider?.connect;
  if (!connect || typeof connect !== "object" || Array.isArray(connect)) {
    return false;
  }
  if (connect.served === false) return false;
  if (connect.one_click_ready === false) return false;
  if (connect.own_app?.required === true) return false;
  if (connect.state !== "ready") return false;
  return connect.one_click_ready === true || connect.served === true;
}

// Whether an OAuth provider requires the org to bring its own OAuth app
// (no platform client configured / registration_required).
export function isByoOAuthProvider(provider) {
  if (!isSignInCredential(provider?.credential)) return false;
  if (hasUnreachableHost(provider)) return false;
  if (
    provider?.oauth_readiness === "oauth_not_built" ||
    provider?.connect?.reason === "oauth_not_built" ||
    provider?.connect?.reason === "connector_oauth_not_built"
  ) {
    return false;
  }
  if (provider?.connect?.served === false) return false;
  return !isOneClickOAuthProvider(provider);
}

export function isOAuthApp(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return false;
  if (isOAuthNotBuiltApp(app)) return false;
  if (app.supports_one_click_oauth === false) return false;
  if (Array.isArray(app.providers)) {
    return app.providers.some((provider) => isOneClickOAuthProvider(provider));
  }
  if (
    app.one_click_mode === "oauth_platform" ||
    app.one_click_mode === "oauth_dcr"
  ) {
    return true;
  }
  if (
    app.supports_one_click_oauth === true ||
    app.supports_platform_oauth === true
  ) {
    return true;
  }
  return false;
}

export function isByoOAuthApp(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return false;
  if (isOAuthNotBuiltApp(app)) return false;
  if (isOAuthApp(app)) return false;
  if (Array.isArray(app.providers)) {
    return app.providers.some(
      (provider) =>
        isByoOAuthProvider(provider) ||
        (app.supports_one_click_oauth === false &&
          isSignInCredential(provider?.credential) &&
          !hasUnreachableHost(provider) &&
          provider?.connect?.served !== false),
    );
  }
  if (app.supports_custom_oauth === true) return true;
  return false;
}

export function isApiKeyApp(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return false;
  if (Array.isArray(app.providers)) {
    return app.providers.some(
      (provider) =>
        !hasUnreachableHost(provider) &&
        authType(provider?.credential) === "api_key",
    );
  }
  if (app.supports_api_key === true) return true;
  if (Array.isArray(app.auth_modes) && app.auth_modes.includes("api_key")) {
    return true;
  }
  return false;
}

export function hasStructuredAuthCapabilities(app) {
  return Boolean(
    app &&
      (Array.isArray(app.auth_modes) ||
        typeof app.default_auth_mode === "string" ||
        app.supports_managed_instant === true ||
        app.supports_one_click_oauth === true ||
        app.supports_custom_oauth === true ||
        app.api_key_only === true ||
        typeof app.auth_label === "string" ||
        isManagedInstantApp(app)),
  );
}

// Crisp Composio-class DS badge for connector cards (OME-1440, OME-1453).
// Never promises 1-Click OAuth when only Bring Your Own OAuth App or API Key
// is configured.
export function appAuthBadge(app) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return null;
  if (isManagedInstantApp(app)) {
    return {
      label: "Instant",
      variant: "instant",
      tooltip: "No API key needed · Managed by Future AGI",
    };
  }
  const hasOneClickOAuth = isOAuthApp(app);
  const hasByoOAuth = isByoOAuthApp(app);
  const hasKey = isApiKeyApp(app);
  if (hasOneClickOAuth && hasKey) {
    return {
      label: "OAuth · Key",
      variant: "dual",
      tooltip: "1-Click OAuth or API Key",
    };
  }
  if (hasOneClickOAuth) {
    return {
      label: "OAuth",
      variant: "oauth",
      tooltip: "1-Click OAuth",
    };
  }
  if (hasByoOAuth && hasKey) {
    return {
      label: "BYO OAuth · Key",
      variant: "dual",
      tooltip: "Bring Your Own OAuth App or API Key",
    };
  }
  if (hasByoOAuth) {
    return {
      label: "BYO OAuth",
      variant: "byo_oauth",
      tooltip: "Bring Your Own OAuth App",
    };
  }
  if (hasKey) {
    if (app.api_key_only === true || app.auth_label === "API key only") {
      return {
        label: "API key only",
        variant: "api_key",
        tooltip: "API key only · OAuth sign-in is not available in this release",
      };
    }
    return {
      label: "API Key",
      variant: "api_key",
      tooltip: "API Key",
    };
  }
  return null;
}

// The auth filters worth offering: only types some listed app genuinely serves.
export function authOptions(apps) {
  const list = apps || [];
  const present = new Set();
  if (list.some(isManagedInstantApp)) present.add("managed_vendor");
  if (list.some(isOAuthApp)) present.add("oauth");
  if (list.some(isByoOAuthApp)) present.add("byo_oauth");
  if (list.some(isApiKeyApp)) present.add("api_key");
  if (list.some((app) => appAuthTypes(app).includes("none"))) {
    present.add("none");
  }
  return Object.entries(AUTH_TYPES)
    .filter(([id]) => present.has(id))
    .map(([id, label]) => ({
      id,
      label: id === "oauth" ? "1-Click OAuth" : label,
    }));
}

// Badges come only from the provider's quality tier (quality.tier in the
// manifest); a value outside the tier enum shows no badge. `color` is the
// MUI chip colour. The hint is said on hover or focus only: a tier is a quiet
// fact, never a warning on every app. Once the app is connected (`connected`),
// a hint asks nothing of the reader before connecting.
const TIER_BADGES = {
  listed: {
    label: "Not reviewed",
    color: "default",
    hint: "Future AGI has not reviewed how this app works with agents. This label does not stop you from connecting. Check what its tools can do before you connect.",
    connectedHint:
      "Future AGI has not reviewed how this app works with agents.",
  },
  official: {
    label: "Official",
    color: "info",
    hint: "Official vendor MCP connector managed through the Future AGI gateway.",
  },
  verified: {
    label: "Verified",
    color: "success",
    hint: "Verified: a Future AGI maintainer reviewed this app.",
  },
  optimized: {
    label: "Optimized",
    color: "primary",
    hint: "Optimized: a Future AGI maintainer reviewed this app, and its tool list is sized to fit an agent's context.",
  },
};

// Honor the provider's own audited quality tier; never upgrade unreviewed
// ("listed") providers or dead/unreachable endpoints to verified or official.
export function effectiveTier(provider) {
  if (!provider) return null;
  if (hasUnreachableHost(provider)) {
    return provider.tier === "listed" ? "listed" : null;
  }
  return provider.tier || null;
}

export function tierBadge(provider, { connected = false } = {}) {
  const tier = effectiveTier(provider);
  const badge = TIER_BADGES[tier];
  if (!badge) return null;
  const { connectedHint, ...shown } = badge;
  return connected && connectedHint ? { ...shown, hint: connectedHint } : shown;
}

export function appToolCount(app) {
  const serverTools = app?.servers?.[0]?.tools;
  if (Array.isArray(serverTools) && serverTools.length > 0) {
    return serverTools.length;
  }
  const provider = currentProvider(app);
  if (Array.isArray(provider?.tools) && provider.tools.length > 0) {
    return provider.tools.length;
  }
  return catalogTools(app).length;
}

export function totalCatalogTools(apps) {
  let total = 0;
  for (const app of apps || []) {
    for (const provider of app?.providers || []) {
      if (Array.isArray(provider?.tools)) {
        total += provider.tools.length;
      }
    }
  }
  return total;
}

const VERIFIED_TIERS = new Set(["verified", "optimized"]);

// Dynamic catalog summary derived strictly from the live catalog records:
// never fabricates verified counts for "listed" / unreviewed entries.
export function summarizeCatalogCounts(apps) {
  const list = Array.isArray(apps) ? apps : [];
  let connectable = 0;
  let comingSoon = 0;
  let verified = 0;
  let inlineTools = 0;
  for (const app of list) {
    if (!app) continue;
    const isHeld = app.status === APP_STATUS.COMING_SOON;
    if (isHeld) comingSoon += 1;
    else connectable += 1;
    const provider = currentProvider(app);
    const tier = effectiveTier(provider);
    if (!isHeld && VERIFIED_TIERS.has(tier)) {
      verified += 1;
    }
    for (const entry of app.providers || []) {
      if (Array.isArray(entry?.tools)) {
        inlineTools += entry.tools.length;
      }
    }
  }
  const uniqueApps = new Set(
    list.map((app) => canonicalProductKey(app)).filter(Boolean),
  ).size;
  const connectionMethods = list.reduce(
    (sum, app) => sum + (Array.isArray(app?.providers) ? app.providers.length : 0),
    0,
  );
  return {
    total: list.length,
    uniqueApps,
    connectionMethods,
    connectable,
    comingSoon,
    verified,
    listed: Math.max(0, list.length - verified),
    inlineTools,
  };
}

export function summarizeCatalogVariantCounts(apps) {
  const list = Array.isArray(apps) ? apps : [];
  const base = summarizeCatalogCounts(list);
  let connectionMethods = 0;
  let readyConnectionMethods = 0;
  const uniqueKeys = new Set();

  for (const app of list) {
    if (!app) continue;
    const canonical = app.canonicalId || canonicalProductKey(app);
    if (canonical) uniqueKeys.add(canonical);

    const providers = Array.isArray(app.providers) ? app.providers : [];
    const explicitMethods = Array.isArray(app.connectionMethods)
      ? app.connectionMethods
      : null;

    if (
      explicitMethods &&
      explicitMethods.length > 0 &&
      explicitMethods.length >= providers.length
    ) {
      connectionMethods += explicitMethods.length;
      readyConnectionMethods += explicitMethods.filter((m) => m?.ready).length;
    } else if (providers.length > 0) {
      connectionMethods += providers.length;
      for (const entry of providers) {
        if (isProviderMethodReady(app, entry)) {
          readyConnectionMethods += 1;
        }
      }
    }
  }

  return {
    ...base,
    uniqueApps: uniqueKeys.size || list.length,
    connectionMethods,
    readyConnectionMethods,
  };
}

// Verbs that can only change an app's data. A tool whose name opens with one
// (create_issue, merge_pull_request, add_issue_comment) is never shown as
// Read, even when a feed marks it read-only by mistake: an access screen that
// calls a write a read is a trust problem.
const WRITE_VERBS = new Set([
  "create",
  "update",
  "delete",
  "merge",
  "add",
  "remove",
  "post",
  "put",
  "patch",
  "send",
  "archive",
  "refund",
  "revoke",
  "close",
  "fork",
  "push",
  "edit",
  "set",
  "write",
  "assign",
  "unassign",
  "approve",
  "cancel",
  "invite",
  "sync",
  "trigger",
  "publish",
  "unpublish",
  "comment",
  "reply",
  "label",
  "star",
  "unstar",
  "lock",
  "unlock",
  "reopen",
  "dismiss",
  "submit",
  "upload",
  "move",
  "copy",
  "rename",
  "enable",
  "disable",
  "start",
  "stop",
  "restart",
  "deploy",
  "destroy",
  "drop",
  "reset",
  "rotate",
  "transfer",
  "bind",
  "unbind",
  "attach",
  "detach",
  "grant",
  "deny",
  "block",
  "unblock",
  "pin",
  "unpin",
  "append",
  "insert",
  "replace",
  "modify",
  "mark",
  "clear",
  "purge",
]);

// The first word of a tool's own name (after any namespace: a virtual
// server's <server_id>__<tool>, or app.tool), in snake_case, kebab-case or
// camelCase.
export function isWriteVerbTool(name) {
  const own = String(name || "").split(/__|\./).pop();
  const first = own
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .split(/[^a-zA-Z0-9]+/)
    .find(Boolean);
  return Boolean(first) && WRITE_VERBS.has(first.toLowerCase());
}

// What a tool does to the app's data, from its read-only hint (a tool on an
// added server takes the hint of the tool the catalog declares under its
// name): "Read", "Write", or null when nothing says. A read-only hint on a
// tool named for a write verb is overruled: it shows Write.
export function toolAccess(tool, declared) {
  const readOnly =
    typeof tool?.read_only === "boolean" ? tool.read_only : declared?.read_only;
  if (typeof readOnly !== "boolean") return null;
  if (readOnly && isWriteVerbTool(tool?.name ?? declared?.name)) return "Write";
  return readOnly ? "Read" : "Write";
}

// Whether the gateway lets a tool run, allowed or after an approval: a tool
// on an added app's server card by the access its virtual server stores, a
// tool in the catalog by its gateway posture.
export function toolRuns(tool) {
  if (tool.access) {
    return tool.access === "allowed" || tool.access === "approval_required";
  }
  return tool.gateway_posture === "allow";
}

// Whether the app is not added yet and its catalog card lists no tools:
// its drawer says they are listed once it is connected.
export function toolsUnlisted(provider, server) {
  const tools = Array.isArray(provider?.tools) ? provider.tools : [];
  return Boolean(provider) && !server && tools.length === 0;
}

// The tools the bundled catalog record lists for an app (name and title),
// for a drawer whose app the catalog API lists with no provider, such as a
// held app: an empty list when the record names none.
export function catalogTools(app) {
  return (app?.id && APP_TOOLS[app.id]) || [];
}

// What an empty tool list does not mean, for an admin: no read-only or
// approval rule follows from it. For an app not added yet, under the
// drawer's Advanced details only.
export const EMPTY_TOOL_LIST_NOTE =
  "An empty list does not establish read-only access or approval requirements. Review the served tools and set a tool policy under MCP > Virtual servers.";
// The fact alone, for a member: no admin's MCP > Virtual servers advice.
export const CATALOG_LISTS_NO_TOOLS =
  "Future AGI's catalog does not list this app's tools.";
export const UNLISTED_TOOLS_CAVEAT = `${CATALOG_LISTS_NO_TOOLS} ${EMPTY_TOOL_LIST_NOTE}`;

export function toolSummary(provider) {
  const tools = Array.isArray(provider?.tools) ? provider.tools : [];
  return {
    allowed: tools.filter(toolRuns).length,
    total: tools.length,
  };
}

// An app's tools as its drawer shows them: the ones its server listed when
// it was added, where the API sends them, else its provider's in the
// catalog.
export function appToolSummary(app) {
  const listed = app?.servers?.[0]?.tools;
  return Array.isArray(listed)
    ? toolSummary({ tools: listed })
    : toolSummary(currentProvider(app));
}

// Why the gateway blocks a declared tool (the catalog API's tool_policy
// reasons).
const DENIALS = {
  posture_deny: "Blocked: the catalog denies this tool.",
  destructive_tool: "Blocked: it can delete or overwrite data.",
  write_tool:
    "Blocked: it changes data, and connector tools that write are blocked.",
  generic_tool:
    "Blocked: its real operation is one of its arguments, which a policy cannot check.",
  approval_not_enforced:
    "Blocked: it is set to ask for approval, and the gateway has no approval step for connector tools.",
};

export function denialText(reason) {
  if (!reason) return null;
  return DENIALS[reason] || "Blocked by the gateway.";
}

// Exact names and name prefixes lead. Other fields only qualify on whole
// words, and related categories never outrank a direct match.
const SEARCH_RANK = {
  NAME_EXACT: 0,
  NAME_PREFIX: 1,
  NAME_WORD: 2,
  NAME_WORD_PREFIX: 3,
  TAG: 4,
  CATEGORY: 5,
  DESCRIPTION: 6,
  VENDOR: 7,
  ID: 8,
  RELATED_CATEGORY: 9,
};

// One-way matches against existing catalogue categories: for example, mail
// can find AgentMail under Email without treating brand names as substrings.
const RELATED_SEARCH_CATEGORIES = new Map([
  ["calendar", "scheduling"],
  ["mail", "email"],
]);
const WORD_CHARS = String.raw`\p{L}\p{M}\p{N}`;

function searchTerms(search) {
  const query = String(search || "")
    .trim()
    .replace(/\s+/g, " ")
    .toLowerCase();
  if (!query) return null;
  const literal = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const wordStart = `(?:^|[^${WORD_CHARS}])(${literal})`;
  const words = nameWords(query);
  // Normalize spaced or hyphenated compound queries (e.g., "git hub" -> "github")
  // only when 2+ meaningful tokens (>=2 chars each) form at least 4 characters.
  const compact =
    words.length >= 2 &&
    words.every((w) => w.length >= 2) &&
    words.join("").length >= 4
      ? words.join("")
      : "";
  return {
    query,
    words,
    compact,
    word: new RegExp(`${wordStart}(?![${WORD_CHARS}])`, "iu"),
    wordPrefix: new RegExp(wordStart, "iu"),
  };
}

function matchApp(app, { query, compact, word, wordPrefix }) {
  if (!app) return null;
  const tags = (app.tags || []).filter((tag) => typeof tag === "string");
  const exactTag = tags.find((tag) => tag.toLowerCase() === query);
  const match = (rank, reason = null) => ({
    rank,
    tagged: Boolean(exactTag),
    reason,
  });

  const name = app.name || "";
  const lowerName = name.toLowerCase();
  if (lowerName === query) return match(SEARCH_RANK.NAME_EXACT);
  if (lowerName.startsWith(query)) return match(SEARCH_RANK.NAME_PREFIX);
  if (word.test(name)) return match(SEARCH_RANK.NAME_WORD);
  if (wordPrefix.test(name)) return match(SEARCH_RANK.NAME_WORD_PREFIX);
  if (compact) {
    const compactAppName = nameWords(name).join("");
    if (compactAppName === compact) return match(SEARCH_RANK.NAME_WORD);
    if (compactAppName.startsWith(compact)) {
      return match(SEARCH_RANK.NAME_WORD_PREFIX);
    }
    const compactId = nameWords(app.id || "").join("");
    if (compactId && compactId === compact) {
      return match(SEARCH_RANK.ID, `Matches id: ${app.id}`);
    }
  }

  const tag = exactTag || tags.find((value) => word.test(value));
  if (tag) return match(SEARCH_RANK.TAG, `Matches tag: ${tag}`);

  const categories = [app.ee_category, ...(app.categories || [])].filter(
    Boolean,
  );
  const category = categories.find(
    (value) => word.test(value) || word.test(categoryLabel(value)),
  );
  if (category) {
    return match(
      SEARCH_RANK.CATEGORY,
      `Matches category: ${categoryLabel(category)}`,
    );
  }

  const excerpt = word.exec(app.description || "")?.[1];
  if (excerpt) return match(SEARCH_RANK.DESCRIPTION, `Matches: ${excerpt}`);

  const vendor = app.vendor?.name;
  if (vendor && word.test(vendor)) {
    return match(SEARCH_RANK.VENDOR, `Matches vendor: ${vendor}`);
  }
  if (Array.isArray(app.variantNames)) {
    for (const variantName of app.variantNames) {
      if (!variantName || variantName === name) continue;
      if (variantName.toLowerCase().startsWith(query)) {
        return match(SEARCH_RANK.NAME_PREFIX, `Includes method: ${variantName}`);
      }
      if (word.test(variantName)) {
        return match(SEARCH_RANK.NAME_WORD, `Includes method: ${variantName}`);
      }
    }
  }
  if (app.id && word.test(app.id)) {
    return match(SEARCH_RANK.ID, `Matches id: ${app.id}`);
  }
  if (Array.isArray(app.variantIds)) {
    const matchedVariantId = app.variantIds.find(
      (vid) => vid && vid !== app.id && word.test(vid),
    );
    if (matchedVariantId) {
      return match(SEARCH_RANK.ID, `Matches id: ${matchedVariantId}`);
    }
  }

  const related = RELATED_SEARCH_CATEGORIES.get(query);
  if (related && categories.includes(related)) {
    return match(
      SEARCH_RANK.RELATED_CATEGORY,
      `Matches category: ${categoryLabel(related)}`,
    );
  }
  return null;
}

// Why a search keeps an app; a visible match in its name needs no reason.
export function searchMatch(app, search) {
  const terms = searchTerms(search);
  return terms ? matchApp(app, terms) : null;
}

// Break ties with an exact tag (GitHub for "git"), then the shorter name
// and A to Z.
export function rankBySearch(apps, search) {
  const terms = searchTerms(search);
  if (!terms) return [];
  const scored = (apps || [])
    .map((app) => ({ app, match: matchApp(app, terms) }))
    .filter(({ match }) => match !== null);
  scored.sort(
    (a, b) =>
      a.match.rank - b.match.rank ||
      Number(b.match.tagged) - Number(a.match.tagged) ||
      String(a.app.name || "").length - String(b.app.name || "").length ||
      String(a.app.name || "").localeCompare(String(b.app.name || "")),
  );
  return scored.map(({ app }) => app);
}

function inCategory(app, category) {
  return (
    app.ee_category === category || (app.categories || []).includes(category)
  );
}

function matchesAuthFilter(app, auth) {
  if (!auth) return true;
  if (auth === "managed_vendor" || auth === "instant") return isInstantApp(app);
  if (auth === "oauth") return isOAuthApp(app);
  if (auth === "byo_oauth") return isByoOAuthApp(app);
  if (auth === "api_key") {
    return isApiKeyApp(app) || appAuthTypes(app).includes("api_key");
  }
  return appAuthTypes(app).includes(auth);
}

function scopedApps(
  apps,
  { view, category, auth },
  { confirmed = () => false, needsSignIn = () => false } = {},
) {
  return (apps || []).filter(
    (app) =>
      (view !== "connected" || confirmed(app)) &&
      (view !== "needs-sign-in" || needsSignIn(app)) &&
      (!category || inCategory(app, category)) &&
      matchesAuthFilter(app, auth),
  );
}

// Apply the selected view before search,
// category and auth type, each optional. While a search term is on they come
// most relevant first (rankBySearch); otherwise in the catalogue's order.
export function filterApps(apps, filters, readiness) {
  const kept = scopedApps(apps, filters, readiness);
  return filters.search?.trim() ? rankBySearch(kept, filters.search) : kept;
}

const nameWords = (name) =>
  name.toLowerCase().match(/[\p{L}\p{M}\p{N}]+/gu) || [];

// A word may have one inserted, missing, swapped or replaced character.
// Short words must match as written: one edit can change most of their meaning.
function wordEdits(word, candidate) {
  if (word === candidate) return 0;
  if (
    Math.max(word.length, candidate.length) < 4 ||
    Math.abs(word.length - candidate.length) > 1
  ) {
    return Infinity;
  }
  const [short, long] =
    word.length <= candidate.length ? [word, candidate] : [candidate, word];
  let i = 0;
  while (i < short.length && short[i] === long[i]) i += 1;
  if (short.length !== long.length) {
    return short.slice(i) === long.slice(i + 1) ? 1 : Infinity;
  }
  if (short.slice(i + 1) === long.slice(i + 1)) return 1;
  return short[i] === long[i + 1] &&
    short[i + 1] === long[i] &&
    short.slice(i + 2) === long.slice(i + 2)
    ? 1
    : Infinity;
}

// Only offer a unique, close correction for an empty search, using full
// app names in the current view and filters, not keywords or descriptions.
export function suggestAppName(apps, filters, readiness) {
  const terms = searchTerms(filters.search);
  if (!terms) return null;
  const words = nameWords(terms.query);
  const length = words.join("").length;
  if (length < 4) return null;
  const candidates = scopedApps(apps, filters, readiness);
  if (candidates.some((app) => matchApp(app, terms))) return null;

  const compactQuery = words.join("");
  let best = Math.min(2, Math.floor(length / 4));
  let suggestion = null;
  let tied = false;
  for (const { name } of candidates) {
    const candidate = nameWords(name || "");
    if (!candidate.length) continue;
    let edits = Infinity;
    if (candidate.length === words.length) {
      edits = words.reduce(
        (sum, word, i) => sum + wordEdits(word, candidate[i]),
        0,
      );
    }
    if (words.length >= 2 || candidate.length >= 2) {
      const compactCandidate = candidate.join("");
      const compactEdits = wordEdits(compactQuery, compactCandidate);
      if (compactEdits < edits) {
        edits = compactEdits;
      }
    }
    if (edits > best) continue;
    if (edits === best && suggestion !== null) {
      if (suggestion !== name) tied = true;
    } else {
      best = edits;
      suggestion = name;
      tied = false;
    }
  }
  return tied ? null : suggestion;
}

// The line by the filter bar: the catalogue's size ("312 apps"), or while a
// search or filter is on, how much of it the list shows ("Showing 14 of 312
// apps"). Nothing before the catalogue is read.
export function appCountText({ total, shown, filtered, complete = true }) {
  if (!total) return "";
  const apps = total === 1 ? "app" : "apps";
  if (!complete) {
    if (!filtered) {
      return `Loading catalog… ${total.toLocaleString()}+ ${apps} loaded`;
    }
    return `Showing ${shown.toLocaleString()} of ${total.toLocaleString()}+ ${apps} (loading more…)`;
  }
  if (!filtered) return `${total} ${apps}`;
  return `Showing ${shown} of ${total} ${apps}`;
}

// The Connected tab count is per app, before search or facet filtering.
export function confirmedAppCount(apps, confirmed) {
  return (apps || []).filter(confirmed).length;
}


const VARIANT_SUFFIX_RE =
  /(?:[-_](?:remote[-_]?mcp|local[-_]?mcp|hosted[-_]?mcp|cloud[-_]?mcp|mcp|local|hosted|remote|api|rest|oauth))+$/i;
const CLOUD_SUFFIX_RE = /[-_]cloud$/i;
const VARIANT_NAME_SUFFIX_RE = /\s+(?:remote\s+)?(?:mcp|local|hosted|api|rest)$/i;

export function canonicalProductKey(app) {
  const id = String(app?.canonicalId || app?.id || "")
    .trim()
    .toLowerCase();
  if (!id) return "";
  const stripped = id.replace(VARIANT_SUFFIX_RE, "");
  return stripped || id;
}

function isProviderMethodReady(app, provider) {
  if (!app || app.status === APP_STATUS.COMING_SOON) return false;
  if (isConnected(app)) return true;
  if (!provider) return false;
  if (provider?.connect?.served === false) return false;
  if (provider?.connect?.served === true) return true;
  if (isManagedVendorCredential(provider?.credential)) {
    return (
      provider?.managed_ready === true ||
      provider?.credential?.managed_ready === true
    );
  }
  if (isSignInCredential(provider?.credential)) {
    return signInServed(provider);
  }
  const mode = provider?.credential?.mode;
  return mode === "shared" || mode === "none";
}

function methodSurfaceLabel(variant, provider) {
  const id = String(variant?.id || "").toLowerCase();
  const kind = String(provider?.kind || "").toLowerCase();
  if (
    variant?.local_only === true ||
    variant?.transport === "stdio" ||
    /[-_]local(?:[-_]|$)/.test(id)
  ) {
    return "Local runtime";
  }
  if (kind.includes("mcp") || /[-_]mcp$/.test(id)) {
    return "Hosted MCP";
  }
  if (kind === "rest_openapi" || variant?.runtime === "rest") {
    return "Connectors runtime";
  }
  if (isManagedVendorCredential(provider?.credential)) {
    return "Managed cloud";
  }
  return "Gateway connector";
}

export function describeConnectionMethodRuntime(variant, provider) {
  if (
    variant?.status === APP_STATUS.COMING_SOON ||
    provider?.connect?.served === false
  ) {
    return heldReason(variant);
  }
  if (isConnected(variant)) {
    return "Connected and ready via gateway";
  }
  const surface = methodSurfaceLabel(variant, provider);
  if (provider?.credential) {
    return `${surface} · ${placementText(provider.credential)}`;
  }
  if (provider?.auth_type === "oauth2" || provider?.auth_type === "oauth") {
    return `${surface} · OAuth sign-in`;
  }
  return `${surface} · Ready via gateway`;
}

function methodRank(method) {
  if (method.status !== APP_STATUS.COMING_SOON && method.ready) return 0;
  if (method.status !== APP_STATUS.COMING_SOON) return 1;
  return 2;
}

function sameVendor(left, right) {
  const leftName = String(left?.vendor?.name || "")
    .trim()
    .toLowerCase();
  const rightName = String(right?.vendor?.name || "")
    .trim()
    .toLowerCase();
  if (leftName && rightName && leftName === rightName) return true;
  const leftDomains = new Set(
    (left?.vendor?.domains || []).map((d) => String(d).toLowerCase()),
  );
  return (right?.vendor?.domains || []).some((d) =>
    leftDomains.has(String(d).toLowerCase()),
  );
}

function preferredDisplayName(variants, primary) {
  const cleanVariant = variants.find(
    (v) =>
      v?.status !== APP_STATUS.COMING_SOON &&
      v?.name &&
      !VARIANT_NAME_SUFFIX_RE.test(v.name),
  );
  if (cleanVariant?.name) return cleanVariant.name;
  const baseClean = variants.find(
    (v) => v?.name && !VARIANT_NAME_SUFFIX_RE.test(v.name),
  );
  if (baseClean?.name) return baseClean.name;
  return primary?.name || primary?.id || "";
}

function buildConnectionMethods(variants, providers) {
  if (variants.length <= 1 && providers.length > 1) {
    const single = variants[0];
    return providers
      .map((provider) => {
        const ready = isProviderMethodReady(single, provider);
        const isHeldProvider =
          single.status === APP_STATUS.COMING_SOON ||
          provider?.connect?.served === false;
        return {
          id: provider.id || single.id,
          name: provider.name || authName(provider?.credential) || provider.id,
          status: isHeldProvider
            ? APP_STATUS.COMING_SOON
            : APP_STATUS.AVAILABLE,
          ready,
          auth: provider?.credential
            ? authName(provider.credential)
            : appAuthText(single),
          runtime: describeConnectionMethodRuntime(
            isHeldProvider ? { ...single, status: APP_STATUS.COMING_SOON } : single,
            provider,
          ),
          providerId: provider.id || null,
        };
      })
      .sort((a, b) => methodRank(a) - methodRank(b));
  }

  return variants
    .map((variant) => {
      const primary = currentProvider(variant) || variant.providers?.[0] || null;
      const ready =
        variant.status !== APP_STATUS.COMING_SOON &&
        (isConnected(variant) ||
          (variant.providers || []).some((p) =>
            isProviderMethodReady(variant, p),
          ));
      return {
        id: variant.id,
        name: variant.name || variant.id,
        status: variant.status || APP_STATUS.AVAILABLE,
        ready,
        auth: appAuthText(variant),
        runtime: describeConnectionMethodRuntime(variant, primary),
        providerId: primary?.id || null,
      };
    })
    .sort((a, b) => methodRank(a) - methodRank(b));
}

/**
 * Group sibling vendor variants (for example `linear` + `linear_mcp` or
 * `grafana` + `grafana-local`) under one app entry with explicit connection
 * methods ordered ready-first.
 */
export function groupCatalogVariants(apps) {
  const list = Array.isArray(apps) ? apps.filter(Boolean) : [];
  if (list.length === 0) return [];

  const byId = new Map(list.map((app) => [String(app.id || "").toLowerCase(), app]));
  const buckets = new Map();
  const order = [];

  for (const app of list) {
    const rawId = String(app.id || "").trim().toLowerCase();
    const replaced = String(
      app?.lifecycle?.replacedBy ||
        app?.lifecycle?.replaced_by ||
        app?.replacedBy ||
        app?.replaced_by ||
        "",
    )
      .trim()
      .toLowerCase();
    let key =
      replaced && byId.has(replaced)
        ? canonicalProductKey(byId.get(replaced))
        : canonicalProductKey(app);
    if (!key) continue;

    if (CLOUD_SUFFIX_RE.test(rawId)) {
      const cloudBase = rawId.replace(CLOUD_SUFFIX_RE, "");
      const existing = buckets.get(cloudBase);
      if (existing && sameVendor(existing[0], app)) {
        key = cloudBase;
      }
    }

    if (!buckets.has(key)) {
      buckets.set(key, [app]);
      order.push(key);
    } else {
      buckets.get(key).push(app);
    }
  }

  // Handle `-cloud` variant appearing before its `-local` sibling.
  for (let i = 0; i < order.length; i += 1) {
    const key = order[i];
    if (!CLOUD_SUFFIX_RE.test(key)) continue;
    const baseKey = key.replace(CLOUD_SUFFIX_RE, "");
    if (buckets.has(baseKey) && buckets.has(key)) {
      const target = buckets.get(baseKey);
      const source = buckets.get(key);
      if (sameVendor(target[0], source[0])) {
        target.push(...source);
        buckets.delete(key);
      }
    }
  }

  const results = [];
  for (const key of order) {
    const variants = buckets.get(key);
    if (!variants) continue;

    if (variants.length === 1) {
      const only = variants[0];
      const providers = Array.isArray(only.providers) ? only.providers : [];
      if (providers.length <= 1) {
        const primary = currentProvider(only) || providers[0] || null;
        results.push({
          ...only,
          canonicalId: key,
          variantIds: [only.id],
          connectionMethods: buildConnectionMethods(variants, providers),
          ...(primary && !only.connectionMethods ? {} : {}),
        });
      } else {
        results.push({
          ...only,
          canonicalId: key,
          variantIds: [only.id],
          connectionMethods: buildConnectionMethods(variants, providers),
        });
      }
      continue;
    }

    // Multiple variants: pick primary variant (ready first, then available, then base).
    const rankedVariants = [...variants].sort((a, b) => {
      const aReady =
        a.status !== APP_STATUS.COMING_SOON &&
        (isConnected(a) ||
          (a.providers || []).some((p) => isProviderMethodReady(a, p)));
      const bReady =
        b.status !== APP_STATUS.COMING_SOON &&
        (isConnected(b) ||
          (b.providers || []).some((p) => isProviderMethodReady(b, p)));
      const aScore = aReady ? 0 : a.status !== APP_STATUS.COMING_SOON ? 1 : 2;
      const bScore = bReady ? 0 : b.status !== APP_STATUS.COMING_SOON ? 1 : 2;
      if (aScore !== bScore) return aScore - bScore;
      if (String(a.id).toLowerCase() === key) return -1;
      if (String(b.id).toLowerCase() === key) return 1;
      return 0;
    });

    const primary = rankedVariants[0];
    const seenProviders = new Set();
    const mergedProviders = [];
    for (const v of rankedVariants) {
      for (const p of v.providers || []) {
        const pid = p?.id || JSON.stringify(p);
        if (!seenProviders.has(pid)) {
          seenProviders.add(pid);
          mergedProviders.push(p);
        }
      }
    }

    const seenServers = new Set();
    const mergedServers = [];
    for (const v of rankedVariants) {
      for (const s of v.servers || []) {
        const sid = s?.server_id || JSON.stringify(s);
        if (!seenServers.has(sid)) {
          seenServers.add(sid);
          mergedServers.push(s);
        }
      }
    }

    const variantIds = [];
    const variantNames = [];
    for (const v of variants) {
      if (v.id && !variantIds.includes(v.id)) variantIds.push(v.id);
      if (v.name && !variantNames.includes(v.name)) variantNames.push(v.name);
    }

    const anyAvailable = variants.some(
      (v) => v.status !== APP_STATUS.COMING_SOON,
    );
    const mergedDescription =
      primary.description?.trim() ||
      variants.find((v) => v.description?.trim())?.description ||
      "";
    const mergedIcon =
      primary.icon || variants.find((v) => v.icon)?.icon || undefined;
    const defaultProviderId =
      primary.default_provider &&
      mergedProviders.some((p) => p.id === primary.default_provider)
        ? primary.default_provider
        : mergedProviders[0]?.id ?? null;

    const mergedTaskIntents = [
      ...new Set(
        variants.flatMap((v) =>
          Array.isArray(v.task_intents) ? v.task_intents : [],
        ),
      ),
    ];
    const oneClickVariant = variants.find(
      (v) => v.one_click === true || Boolean(v.one_click_mode),
    );
    const instantVariant = variants.find(
      (v) => v.instant === true || v.one_click_mode === "instant",
    );
    const anyTriggers = variants.some((v) => hasTriggers(v));

    results.push({
      ...primary,
      name: preferredDisplayName(variants, primary),
      description: mergedDescription,
      ...(mergedIcon ? { icon: mergedIcon } : {}),
      ...(mergedTaskIntents.length ? { task_intents: mergedTaskIntents } : {}),
      ...(oneClickVariant
        ? {
            one_click: true,
            one_click_mode:
              primary.one_click_mode || oneClickVariant.one_click_mode || null,
            quick_connect_url:
              primary.quick_connect_url ||
              oneClickVariant.quick_connect_url ||
              undefined,
          }
        : {}),
      ...(instantVariant ? { instant: true } : {}),
      ...(anyTriggers ? { has_triggers: true } : {}),
      status: anyAvailable
        ? primary.status === APP_STATUS.COMING_SOON
          ? APP_STATUS.AVAILABLE
          : primary.status || APP_STATUS.AVAILABLE
        : APP_STATUS.COMING_SOON,
      default_provider: defaultProviderId,
      providers: mergedProviders,
      servers: mergedServers,
      canonicalId: key,
      variantIds,
      variantNames,
      connectionMethods: buildConnectionMethods(variants, mergedProviders),
    });
  }

  return results;
}
