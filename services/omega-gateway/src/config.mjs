// Gateway configuration.
//
// Cloud mode (the default) enforces HTTPS-only remote EE and issuer URLs that
// are not loopback, HTTPS browser origins, TLS Redis (`rediss://`), a pinned
// assertion issuer, and no static operator credential.
// Local mode (OMEGA_GATEWAY_MODE=local) is the inverse fence for a loopback
// development stack: every URL and origin must be loopback, and the listener
// binds 127.0.0.1 only.
// Local-container mode (OMEGA_GATEWAY_MODE=local-container) is for self-hosted
// Docker/Compose deployments: it binds HOST (default 0.0.0.0), admits HTTPS to
// any host and HTTP to loopback, host.docker.internal, or hosts explicitly
// listed in OMEGA_GATEWAY_LOCAL_HOSTS, and still requires a JWKS file and route
// policy.
import fs from "node:fs";
import { parsePublicKeys } from "./assertion.mjs";
import { DEFAULT_PROBE_CIDRS, parseTrustedProxies } from "./client-ip.mjs";

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "0.0.0.0", "::1"]);
const VALID_MODES = new Set(["cloud", "local", "local-container"]);

function hostOf(url) {
  return url.hostname.toLowerCase().replace(/^\[|\]$/g, "");
}

function isLocalHost(hostname) {
  return (
    LOOPBACK_HOSTS.has(hostname) ||
    hostname.endsWith(".local") ||
    hostname.endsWith(".localhost")
  );
}

function isLoopback(hostname) {
  return (
    hostname === "localhost" || hostname === "127.0.0.1" || hostname === "::1"
  );
}

function parseLocalHosts(value) {
  const hosts = new Set(["host.docker.internal"]);
  if (typeof value !== "string" || value.trim() === "") return hosts;
  for (const part of value.split(/[,\s]+/)) {
    const trimmed = part.trim().toLowerCase();
    if (!trimmed) continue;
    if (!/^[a-z0-9][a-z0-9.-]{0,252}$/.test(trimmed)) {
      throw new Error(
        `OMEGA_GATEWAY_LOCAL_HOSTS contains an invalid hostname: ${trimmed}`,
      );
    }
    hosts.add(trimmed);
  }
  return hosts;
}

function isLocalContainerHost(hostname, localHosts) {
  return isLoopback(hostname) || localHosts.has(hostname);
}

function checkServiceUrl(name, value, mode, localHosts = parseLocalHosts("")) {
  if (typeof value !== "string" || value.trim() === "")
    throw new Error(`${name} is required`);
  const url = new URL(value.trim());
  if (url.username || url.password || url.search || url.hash) {
    throw new Error(
      `${name} must not contain credentials, query parameters, or fragments`,
    );
  }
  const hostname = hostOf(url);
  if (mode === "local") {
    if (url.protocol !== "http:" && url.protocol !== "https:")
      throw new Error(`${name} must use http or https`);
    if (!isLoopback(hostname))
      throw new Error(`${name} must be a loopback address in local mode`);
    return url;
  }
  if (mode === "local-container") {
    if (url.protocol !== "http:" && url.protocol !== "https:")
      throw new Error(`${name} must use http or https`);
    if (url.protocol === "http:" && !isLocalContainerHost(hostname, localHosts))
      throw new Error(
        `${name} must use https, or its host must be loopback, host.docker.internal, or listed in OMEGA_GATEWAY_LOCAL_HOSTS in local-container mode`,
      );
    return url;
  }
  if (url.protocol !== "https:") throw new Error(`${name} must use https`);
  if (isLocalHost(hostname))
    throw new Error(`${name} must identify a remote cloud deployment`);
  return url;
}

export function normalizeRemoteBaseUrl(
  value,
  mode = "cloud",
  localHosts = parseLocalHosts(""),
) {
  return checkServiceUrl(
    "OMEGA_REMOTE_BASE_URL",
    value,
    mode,
    localHosts,
  ).href.replace(/\/+$/, "");
}

export function parseAllowedOrigins(
  value,
  mode = "cloud",
  localHosts = parseLocalHosts(""),
) {
  if (!value || value.trim() === "") return [];
  return value
    .split(",")
    .map((origin) => origin.trim())
    .filter(Boolean)
    .map((origin) => {
      const url = new URL(origin);
      if (url.pathname !== "/" || url.search || url.hash)
        throw new Error(
          `OMEGA_ALLOWED_ORIGINS must contain origins without paths or queries: ${origin}`,
        );
      const hostname = hostOf(url);
      if (mode === "local") {
        if (!isLoopback(hostname))
          throw new Error(
            `OMEGA_ALLOWED_ORIGINS must be loopback in local mode: ${origin}`,
          );
        return url.origin;
      }
      if (mode === "local-container") {
        if (url.protocol !== "http:" && url.protocol !== "https:")
          throw new Error(
            `OMEGA_ALLOWED_ORIGINS must use http or https: ${origin}`,
          );
        if (
          url.protocol === "http:" &&
          !isLocalContainerHost(hostname, localHosts)
        )
          throw new Error(
            `OMEGA_ALLOWED_ORIGINS must use https, or its host must be loopback, host.docker.internal, or listed in OMEGA_GATEWAY_LOCAL_HOSTS in local-container mode: ${origin}`,
          );
        return url.origin;
      }
      if (url.protocol !== "https:")
        throw new Error(
          `OMEGA_ALLOWED_ORIGINS contains a non-HTTPS origin: ${origin}`,
        );
      if (isLocalHost(hostname))
        throw new Error(
          `OMEGA_ALLOWED_ORIGINS contains a local origin: ${origin}`,
        );
      return url.origin;
    });
}

function normalizeBasePath(value) {
  const raw = (value || "").trim();
  if (raw === "" || raw === "/") return "";
  const valid =
    /^(?:\/[A-Za-z0-9._-]+)+\/?$/.test(raw) &&
    !raw.split("/").some((segment) => segment === "." || segment === "..");
  if (!valid)
    throw new Error(
      "OMEGA_GATEWAY_BASE_PATH must be an absolute path such as /omega/api",
    );
  return raw.replace(/\/+$/, "");
}

function boundedNumber(value, fallback, min, max) {
  const candidate = Number(value ?? fallback);
  return Number.isFinite(candidate)
    ? Math.min(Math.max(candidate, min), max)
    : fallback;
}

function optionalBoundedNumber(value, min, max) {
  if (value === undefined || value === null || String(value).trim() === "") {
    return undefined;
  }
  const candidate = Number(value);
  return Number.isFinite(candidate)
    ? Math.min(Math.max(candidate, min), max)
    : undefined;
}

function readPublicKeys(env) {
  const file = env.OMEGA_ASSERTION_JWKS_FILE?.trim();
  if (!file) return null;
  return parsePublicKeys(JSON.parse(fs.readFileSync(file, "utf8")));
}

function flag(name, value, fallback) {
  const raw = (value ?? "").trim().toLowerCase();
  if (raw === "") return fallback;
  if (raw === "on" || raw === "true" || raw === "1") return true;
  if (raw === "off" || raw === "false" || raw === "0") return false;
  throw new Error(`${name} must be on or off`);
}

function parseRedisStoreConfig(
  env,
  mode,
  localHosts,
  { urlVar, passwordFileVar, requiredInCloud = false, emptyValue = null },
) {
  const value = env[urlVar]?.trim();
  if (!value) {
    if (requiredInCloud && mode === "cloud")
      throw new Error(
        `${urlVar} is required in cloud mode so limits hold across replicas`,
      );
    return emptyValue;
  }
  const url = new URL(value);
  if (url.protocol !== "redis:" && url.protocol !== "rediss:")
    throw new Error(`${urlVar} must use redis or rediss`);
  if (url.search || url.hash)
    throw new Error(
      `${urlVar} must not carry query parameters or fragments`,
    );
  const allowInsecureCloudRedis = flag(
    "OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD",
    env.OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD,
    false,
  );
  if (
    mode === "cloud" &&
    url.protocol !== "rediss:" &&
    !allowInsecureCloudRedis
  ) {
    throw new Error(
      `${urlVar} must use rediss:// in cloud mode (or set OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=on)`,
    );
  }
  if (mode === "local" && !isLoopback(hostOf(url)))
    throw new Error(`${urlVar} must be a loopback address in local mode`);
  if (
    mode === "local-container" &&
    !isLocalContainerHost(hostOf(url), localHosts)
  )
    throw new Error(
      `${urlVar} must be loopback, host.docker.internal, or listed in OMEGA_GATEWAY_LOCAL_HOSTS in local-container mode`,
    );
  const db =
    url.pathname && url.pathname !== "/" ? Number(url.pathname.slice(1)) : 0;
  if (!Number.isInteger(db) || db < 0 || db > 15)
    throw new Error(`${urlVar} database must be 0-15`);
  let password = decodeURIComponent(url.password || "");
  const passwordFile = env[passwordFileVar]?.trim();
  if (passwordFile) {
    const fileSecret = fs.readFileSync(passwordFile, "utf8").replace(/[\r\n]+$/, "");
    if (!fileSecret) {
      throw new Error(`${passwordFileVar} must not be empty`);
    }
    password = fileSecret;
  }
  return {
    kind: "redis",
    tls: url.protocol === "rediss:",
    host: hostOf(url),
    port: Number(url.port || 6379),
    username: decodeURIComponent(url.username || ""),
    password,
    db,
  };
}

// Rate-limit buckets are shared between gateway replicas through Redis. Without a URL
// each replica keeps its own buckets, which only local / local-container modes allow.
function rateLimitStore(env, mode, localHosts) {
  return parseRedisStoreConfig(env, mode, localHosts, {
    urlVar: "OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL",
    passwordFileVar: "OMEGA_GATEWAY_RATE_LIMIT_REDIS_PASSWORD_FILE",
    requiredInCloud: true,
    emptyValue: { kind: "memory" },
  });
}

// Dedicated Django auth-revocation Redis feed for API-key assertion pooling.
// NEVER falls back to OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: self-host compose and Helm
// deployments frequently point rate-limit Redis at a separate gateway-local Redis instance
// that does not receive Django's `fi:auth:revoked:*` markers or `fi:auth:revoke` pub/sub.
// When unset, API-key assertion pooling stays disabled (fail-closed to synchronous count=1).
function authRevocationStore(env, mode, localHosts) {
  return parseRedisStoreConfig(env, mode, localHosts, {
    urlVar: "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL",
    passwordFileVar: "OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_PASSWORD_FILE",
    requiredInCloud: false,
    emptyValue: null,
  });
}

// Gateway and request spans go to a Future AGI Observe project. The key pair
// is read from a file, never from the environment or a command line.
function otlpConfig(env, mode, localHosts) {
  const value = env.OMEGA_GATEWAY_OTLP_TRACES_URL?.trim();
  if (!value) return null;
  const url = checkServiceUrl(
    "OMEGA_GATEWAY_OTLP_TRACES_URL",
    value,
    mode,
    localHosts,
  );
  const file = env.OMEGA_GATEWAY_OTLP_CREDENTIALS_FILE?.trim();
  let credentials = null;
  if (file) {
    const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
    if (
      typeof parsed?.apiKey !== "string" ||
      typeof parsed?.secretKey !== "string" ||
      !parsed.apiKey ||
      !parsed.secretKey
    ) {
      throw new Error(
        'OMEGA_GATEWAY_OTLP_CREDENTIALS_FILE must hold {"apiKey", "secretKey"}',
      );
    }
    credentials = { apiKey: parsed.apiKey, secretKey: parsed.secretKey };
  }
  return {
    url: url.href,
    credentials,
    projectName: env.OMEGA_GATEWAY_OTLP_PROJECT?.trim() || "omega-console-ops",
    serviceName: "omega-gateway",
  };
}

// The Console-origin listener: the Console's static build and its API on their
// own origin, which accepts pre-minted assertions only.
function consoleOriginConfig(
  env,
  mode,
  allowedOrigins,
  publicKeys,
  basePath,
  localHosts,
) {
  const origin = env.OMEGA_CONSOLE_ORIGIN?.trim();
  if (!origin) return null;
  // The API and the static build share the origin: the API lives under this base path,
  // while static Console paths live under /omega/console. Without an API base path every
  // file would be routed as an API call.
  if (!basePath)
    throw new Error(
      "OMEGA_CONSOLE_ORIGIN requires OMEGA_GATEWAY_BASE_PATH (for example /omega/api)",
    );
  const [parsed] = parseAllowedOrigins(origin, mode, localHosts);
  if (!parsed) throw new Error("OMEGA_CONSOLE_ORIGIN must be one origin");
  const ancestors = env.OMEGA_CONSOLE_FRAME_ANCESTORS?.trim()
    ? parseAllowedOrigins(env.OMEGA_CONSOLE_FRAME_ANCESTORS, mode, localHosts)
    : allowedOrigins;
  if (ancestors.length === 0)
    throw new Error(
      "OMEGA_CONSOLE_FRAME_ANCESTORS (or OMEGA_ALLOWED_ORIGINS) must name the Future AGI origin",
    );
  if (ancestors.includes(parsed))
    throw new Error(
      "OMEGA_CONSOLE_ORIGIN must differ from the Future AGI origin it is framed by",
    );
  // Every request on this origin is keyed and admitted on assertion claims alone, so the
  // signature must be checked here, not only in EE.
  if (!publicKeys)
    throw new Error("OMEGA_CONSOLE_ORIGIN needs OMEGA_ASSERTION_JWKS_FILE");
  const staticDir = env.OMEGA_CONSOLE_STATIC_DIR?.trim() || "";
  if (staticDir && !staticDir.startsWith("/"))
    throw new Error("OMEGA_CONSOLE_STATIC_DIR must be an absolute path");
  const trustedTypes = (env.OMEGA_CONSOLE_TRUSTED_TYPES || "report")
    .trim()
    .toLowerCase();
  if (trustedTypes !== "report" && trustedTypes !== "enforce")
    throw new Error("OMEGA_CONSOLE_TRUSTED_TYPES must be report or enforce");
  return {
    origin: parsed,
    frameAncestors: ancestors,
    staticDir,
    trustedTypes,
    host: mode === "local" ? "127.0.0.1" : env.HOST?.trim() || "0.0.0.0",
    port: Number(env.OMEGA_CONSOLE_PORT ?? 8081),
  };
}

export function loadConfig(env = process.env) {
  const modeValue = (env.OMEGA_GATEWAY_MODE || "cloud").trim().toLowerCase();
  if (!VALID_MODES.has(modeValue))
    throw new Error(
      "OMEGA_GATEWAY_MODE must be cloud, local, or local-container",
    );
  const mode = modeValue;
  const localHosts = parseLocalHosts(env.OMEGA_GATEWAY_LOCAL_HOSTS);
  const exchangeUrl = env.OMEGA_SESSION_EXCHANGE_URL?.trim() || "";
  if (!exchangeUrl) {
    throw new Error(
      "OMEGA_SESSION_EXCHANGE_URL is required for tenant-bound sessions",
    );
  }
  if (env.OMEGA_UPSTREAM_TOKEN?.trim()) {
    throw new Error(
      "OMEGA_UPSTREAM_TOKEN is not supported; use a tenant-bound session exchange",
    );
  }
  checkServiceUrl("OMEGA_SESSION_EXCHANGE_URL", exchangeUrl, mode, localHosts);
  const issuer = env.OMEGA_ASSERTION_ISSUER?.trim() || "";
  const assertionPublicKeys = readPublicKeys(env);
  const routePolicyFile = env.OMEGA_GATEWAY_ROUTE_POLICY_FILE?.trim() || "";
  // Rate limits, role floors and the Console origin are keyed on assertion claims, so in
  // cloud and local-container modes a forged claim must never reach them: the gateway checks
  // signatures itself. Cloud mode also requires a pinned assertion issuer.
  if ((mode === "cloud" || mode === "local-container") && !assertionPublicKeys)
    throw new Error(`OMEGA_ASSERTION_JWKS_FILE is required in ${mode} mode`);
  if (mode === "cloud" && !issuer)
    throw new Error("OMEGA_ASSERTION_ISSUER is required in cloud mode");
  if (mode === "local-container" && !routePolicyFile)
    throw new Error(
      "OMEGA_GATEWAY_ROUTE_POLICY_FILE is required in local-container mode",
    );
  const allowedOrigins = parseAllowedOrigins(
    env.OMEGA_ALLOWED_ORIGINS,
    mode,
    localHosts,
  );
  const basePath = normalizeBasePath(env.OMEGA_GATEWAY_BASE_PATH);
  const trustedProxyRaw =
    env.OMEGA_GATEWAY_TRUSTED_PROXIES?.trim() ||
    env.TRUSTED_PROXY_CIDRS?.trim() ||
    "";
  const trustedProxies = parseTrustedProxies(
    trustedProxyRaw,
    env.OMEGA_GATEWAY_TRUSTED_PROXIES?.trim()
      ? "OMEGA_GATEWAY_TRUSTED_PROXIES"
      : "TRUSTED_PROXY_CIDRS",
  );
  const probeCidrs = env.OMEGA_GATEWAY_PROBE_CIDRS?.trim()
    ? parseTrustedProxies(
        env.OMEGA_GATEWAY_PROBE_CIDRS.trim(),
        "OMEGA_GATEWAY_PROBE_CIDRS",
      )
    : DEFAULT_PROBE_CIDRS;
  const requestTimeoutMs = boundedNumber(
    env.OMEGA_REQUEST_TIMEOUT_MS,
    15_000,
    1_000,
    120_000,
  );
  const agentDraftTimeoutMs = boundedNumber(
    env.OMEGA_AGENT_DRAFT_TIMEOUT_MS,
    35_000,
    1_000,
    120_000,
  );
  const maxBodyBytes = boundedNumber(
    env.OMEGA_MAX_BODY_BYTES,
    1_048_576,
    1_024,
    10_485_760,
  );
  const maxBundleBytes = boundedNumber(
    env.OMEGA_MAX_BUNDLE_BYTES,
    67_108_864,
    1_048_576,
    268_435_456,
  );
  const maxBufferedBytes = Math.max(
    maxBundleBytes,
    boundedNumber(
      env.OMEGA_MAX_BUFFERED_BYTES,
      268_435_456,
      1_048_576,
      1_073_741_824,
    ),
  );
  const defaultWorkspaceBufferedBytes = Math.min(
    maxBufferedBytes,
    Math.max(maxBundleBytes, Math.floor(maxBufferedBytes / 8)),
  );
  const maxWorkspaceBufferedBytes = Math.min(
    maxBufferedBytes,
    boundedNumber(
      env.OMEGA_MAX_WORKSPACE_BUFFERED_BYTES,
      defaultWorkspaceBufferedBytes,
      1_048_576,
      maxBufferedBytes,
    ),
  );
  const maxJsonBufferedBytes = boundedNumber(
    env.OMEGA_MAX_JSON_BUFFERED_BYTES,
    Math.max(maxBodyBytes * 16, 16_777_216),
    maxBodyBytes,
    268_435_456,
  );
  const maxWorkspaceJsonBufferedBytes = Math.min(
    maxJsonBufferedBytes,
    Math.max(maxBodyBytes * 2, Math.floor(maxJsonBufferedBytes / 8)),
  );
  return {
    mode,
    remoteBaseUrl: normalizeRemoteBaseUrl(
      env.OMEGA_REMOTE_BASE_URL,
      mode,
      localHosts,
    ),
    exchangeUrl,
    allowedOrigins,
    basePath,
    // Plain local mode never listens beyond loopback; local-container and cloud honor HOST.
    host: mode === "local" ? "127.0.0.1" : env.HOST?.trim() || "0.0.0.0",
    port: Number(env.PORT ?? 8080),
    maxBodyBytes,
    // Unauthenticated trigger-signature routes are capped tightly before EE verifies the signature.
    maxTriggerBytes: boundedNumber(
      env.OMEGA_MAX_TRIGGER_BYTES,
      65_536,
      1_024,
      1_048_576,
    ),
    // Routes whose manifest body class is `bundle` (project bundles and file
    // writes) may exceed the JSON cap.
    maxBundleBytes,
    // Process-wide cap on concurrently buffered bundle/upload request bodies so trickled uploads cannot OOM the pod.
    // Floor at maxBundleBytes so a single legal bundle upload is never rejected by the global cap.
    maxBufferedBytes,
    // Per-workspace cap on concurrently buffered bundle/upload bytes so one workspace cannot starve others.
    maxWorkspaceBufferedBytes,
    // Separate pool for JSON and trigger bodies (<= maxBodyBytes) so ordinary writes never compete with bundles.
    maxJsonBufferedBytes,
    maxWorkspaceJsonBufferedBytes,
    // Per-request deadline for receiving JSON/trigger request bodies (bundles also enforce a minimum upload rate).
    bodyReadTimeoutMs: boundedNumber(
      env.OMEGA_BODY_READ_TIMEOUT_MS,
      30_000,
      1_000,
      120_000,
    ),
    // Minimum upload rate for bundle bodies so stalled uploads abort well before the hard ceiling.
    bodyMinBytesPerSec: boundedNumber(
      env.OMEGA_BODY_MIN_BYTES_PER_SEC,
      65_536,
      1_024,
      10_485_760,
    ),
    bodyRateWindowMs: boundedNumber(
      env.OMEGA_BODY_RATE_WINDOW_MS,
      10_000,
      100,
      60_000,
    ),
    // Bound session exchange and upstream connection establishment. The timer
    // is cleared as soon as upstream headers arrive, so an accepted SSE stream
    // remains long-lived while a dead dependency fails promptly.
    requestTimeoutMs,
    // Drafting is a bounded synchronous model call (30s in EE), unlike task admission.
    agentDraftTimeoutMs,
    // Time to upstream response headers, by the manifest's timeout class. Once headers
    // arrive the body is piped with no total timer, so streams and downloads stay open.
    // SSE and long-poll `/events` routes default to >= 35s so poll wait windows never hit 504.
    timeouts: {
      read: requestTimeoutMs,
      write: boundedNumber(env.OMEGA_WRITE_TIMEOUT_MS, 30_000, 1_000, 300_000),
      model: agentDraftTimeoutMs,
      stream: boundedNumber(
        env.OMEGA_STREAM_TIMEOUT_MS,
        Math.max(requestTimeoutMs, 35_000),
        1_000,
        120_000,
      ),
    },
    // Required in cloud mode (above); optional on loopback.
    assertionIssuer: issuer,
    assertionPublicKeys,
    // Pre-exchange API-key-digest LRU limiter. When capacity and perSecond are unset, each
    // request aligns to the target route's active identity rate class; env overrides let
    // operators tune the ceiling or table bound.
    apiKeyDigestLimit: {
      maxEntries: Math.floor(
        boundedNumber(
          env.OMEGA_GATEWAY_API_KEY_DIGEST_MAX_ENTRIES,
          10_000,
          1,
          200_000,
        ),
      ),
      capacity: optionalBoundedNumber(
        env.OMEGA_GATEWAY_API_KEY_DIGEST_CAPACITY,
        1,
        100_000,
      ),
      perSecond: optionalBoundedNumber(
        env.OMEGA_GATEWAY_API_KEY_DIGEST_PER_SECOND,
        0.001,
        100_000,
      ),
    },
    // Bounded LRU pool of short-lived single-use assertions minted in small batches for
    // admitted API-key calls. Each assertion is popped once (preserving EE one-use jti/nonce
    // replay checks), TTL is clamped strictly below exp - refreshSkewMs, and setting
    // TTL_MS=0 or BATCH_SIZE=1 disables pooling.
    assertionCache: {
      maxEntries: Math.floor(
        boundedNumber(
          env.OMEGA_GATEWAY_ASSERTION_CACHE_MAX_ENTRIES,
          4_096,
          1,
          100_000,
        ),
      ),
      batchSize: Math.floor(
        boundedNumber(
          env.OMEGA_GATEWAY_ASSERTION_CACHE_BATCH_SIZE,
          8,
          1,
          8,
        ),
      ),
      ttlMs: Math.floor(
        boundedNumber(
          env.OMEGA_GATEWAY_ASSERTION_CACHE_TTL_MS,
          15_000,
          0,
          45_000,
        ),
      ),
      refreshSkewMs: Math.floor(
        boundedNumber(
          env.OMEGA_GATEWAY_ASSERTION_CACHE_REFRESH_SKEW_MS,
          20_000,
          0,
          45_000,
        ),
      ),
    },
    rateLimitStore: rateLimitStore(env, mode, localHosts),
    authRevocationStore: authRevocationStore(env, mode, localHosts),
    // Trusted proxy CIDRs (OMEGA_GATEWAY_TRUSTED_PROXIES / TRUSTED_PROXY_CIDRS). When set,
    // X-Forwarded-For is consulted only from matching peers and walked right-to-left.
    trustedProxies,
    // Legacy hop fallback used only when trustedProxies is empty (0 = socket address).
    trustedProxyHops: boundedNumber(
      env.OMEGA_GATEWAY_TRUSTED_PROXY_HOPS,
      0,
      0,
      5,
    ),
    // Networks allowed to see detailed dependency checks on /readyz.
    probeCidrs,
    // The public share class stays closed unless this flag opens it.
    publicShare: flag(
      "OMEGA_GATEWAY_PUBLIC_SHARE",
      env.OMEGA_GATEWAY_PUBLIC_SHARE,
      false,
    ),
    // Graceful drain on SIGTERM.
    drainMs: boundedNumber(env.OMEGA_GATEWAY_DRAIN_MS, 10_000, 0, 30_000),
    // `/readyz` requires EE 200 JSON { status: "ready", ready: true } (<=64 KiB)
    // at this path and a 401 refusal from the session exchange's unauthenticated GET.
    eeReadyPath:
      normalizeBasePath(env.OMEGA_GATEWAY_EE_READY_PATH || "/readyz") ||
      "/readyz",
    // The Console route manifest is loaded from EE at runtime (manifest-source.mjs): the GET is
    // signed with a key of the host-event secrets file EE also reads (same setting name), the
    // first key unless OMEGA_GATEWAY_HOST_EVENTS_KEY_ID names one. Unset or refused, the gateway
    // serves no Console route. The route policy file (route-policy.mjs) is required the same way.
    routeManifest: {
      secretsFile: env.OMEGA_HOST_EVENTS_SECRETS_FILE?.trim() || "",
      keyId: env.OMEGA_GATEWAY_HOST_EVENTS_KEY_ID?.trim() || "",
      refreshMs: boundedNumber(
        env.OMEGA_GATEWAY_ROUTE_MANIFEST_REFRESH_MS,
        30_000,
        1_000,
        600_000,
      ),
      timeoutMs: boundedNumber(
        env.OMEGA_GATEWAY_ROUTE_MANIFEST_TIMEOUT_MS,
        12_000,
        500,
        30_000,
      ),
      maxStaleMs: boundedNumber(
        env.OMEGA_GATEWAY_ROUTE_MANIFEST_MAX_STALE_MS,
        300_000,
        0,
        3_600_000,
      ),
      missRefreshCooldownMs: boundedNumber(
        env.OMEGA_GATEWAY_ROUTE_MANIFEST_MISS_COOLDOWN_MS,
        2_000,
        0,
        60_000,
      ),
    },
    routePolicyFile,
    otlp: otlpConfig(env, mode, localHosts),
    consoleOrigin: consoleOriginConfig(
      env,
      mode,
      allowedOrigins,
      assertionPublicKeys,
      basePath,
      localHosts,
    ),
  };
}
