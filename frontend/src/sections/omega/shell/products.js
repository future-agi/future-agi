// Which product a route belongs to. The route is the source of truth for the
// active product (/dashboard/console/* is Omega Console, /dashboard/gateway/*
// is AI Gateway, everything else is Future AGI). The last-opened top-level
// section is remembered per authenticated user ID in localStorage so returning
// to "/" or signing in opens that section, defaulting to Future AGI.

import { paths } from "src/routes/paths";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import * as omegaFlags from "./flags";
import { GATEWAY_STATE, gatewayProbeState } from "./gatewayProbe";

export const PRODUCT = {
  FUTURE_AGI: "future-agi",
  OMEGA_CONSOLE: "omega-console",
  AI_GATEWAY: "ai-gateway",
};

export const PRODUCTS = [
  {
    id: PRODUCT.FUTURE_AGI,
    label: "Future AGI",
    description: "Build, evaluate and observe",
  },
  {
    id: PRODUCT.AI_GATEWAY,
    label: "AI Gateway",
    description: "Route and govern models",
  },
  {
    id: PRODUCT.OMEGA_CONSOLE,
    label: "Omega Console",
    description: "Hosted agents for your team",
  },
];

// A build (or partial test mock) without the full dashboard paths object still
// loads this module safely: every route falls back to its fixed URL.
const DASHBOARD_ROOT = paths?.dashboard?.root ?? "/dashboard";
const CONSOLE_ROOT = paths?.dashboard?.console?.root ?? "/dashboard/console";
const GATEWAY_ROOT = paths?.dashboard?.gateway?.root ?? "/dashboard/gateway";
const OMEGA_LANDING_ROOT = paths?.dashboard?.omegaLanding ?? "/dashboard/home";

const FALLBACK_HOST_PATH = paths?.dashboard?.develop ?? "/dashboard/develop";
const LAST_PRODUCT_STORAGE_PREFIX = "fi:last-product:";
const VALID_PRODUCTS = new Set(Object.values(PRODUCT));

export const GATEWAY_LANDING_PATH = GATEWAY_ROOT;

/** Future AGI's own landing page: Get started on a self-hosted build, Falcon AI elsewhere. */
export const defaultLandingPath = (isOSS) =>
  isOSS
    ? (paths?.dashboard?.getstarted ?? "/dashboard/get-started")
    : (paths?.dashboard?.falconAI ?? "/dashboard/falcon-ai");

/**
 * True when Omega Console is enabled OR the auto-probe is still in flight
 * (so /dashboard/home is registered and will hold until the probe settles).
 */
export function isOmegaLandingAvailable() {
  if (omegaFlags.isOmegaConsoleEnabled?.()) return true;
  const switchMode = omegaFlags.omegaConsoleSwitch?.();
  const autoMode = omegaFlags.OMEGA_SWITCH?.AUTO ?? "auto";
  return (
    switchMode === autoMode && gatewayProbeState() === GATEWAY_STATE.CHECKING
  );
}

function startsWithSegment(pathname, root) {
  return pathname === root || pathname.startsWith(`${root}/`);
}

function normalizePathname(pathname = "") {
  if (typeof pathname !== "string") return "";
  const [withoutQuery] = pathname.split(/[?#]/);
  if (!withoutQuery) return "";
  const trimmed = withoutQuery.replace(/\/+$/, "");
  return trimmed || "/";
}

function normalizeUserId(userId) {
  if (typeof userId !== "string" && typeof userId !== "number") return null;
  const normalized = String(userId).trim();
  return normalized || null;
}

export function isValidProduct(productId) {
  return typeof productId === "string" && VALID_PRODUCTS.has(productId);
}

export function lastProductStorageKey(userId) {
  const id = normalizeUserId(userId);
  return id ? `${LAST_PRODUCT_STORAGE_PREFIX}${id}` : null;
}

export function readLastProduct(userId) {
  const key = lastProductStorageKey(userId);
  if (!key) return null;
  try {
    const value = localStorage.getItem(key);
    return isValidProduct(value) ? value : null;
  } catch {
    return null;
  }
}

export function writeLastProduct(userId, productId) {
  const key = lastProductStorageKey(userId);
  if (!key || !isValidProduct(productId)) return;
  try {
    localStorage.setItem(key, productId);
  } catch {
    // Ignore storage errors (private mode, disabled storage, or quota exceeded).
  }
}

export function readStoredRedirectUrl() {
  try {
    return localStorage.getItem("redirectUrl");
  } catch {
    return null;
  }
}

export function readSessionUserId() {
  try {
    return normalizeUserId(sessionStorage.getItem(SS_KEY_USER_ID));
  } catch {
    return null;
  }
}

export function isConsolePath(pathname = "") {
  return startsWithSegment(pathname, CONSOLE_ROOT);
}

export function isGatewayPath(pathname = "") {
  return startsWithSegment(pathname, GATEWAY_ROOT);
}

export function isTransientLandingPath(pathname = "") {
  const normalized = normalizePathname(pathname);
  if (!normalized || normalized === "/") return true;
  if (normalized === DASHBOARD_ROOT) return true;
  if (startsWithSegment(normalized, OMEGA_LANDING_ROOT)) return true;
  if (startsWithSegment(normalized, "/dashboard/squad")) return true;
  if (startsWithSegment(normalized, "/auth")) return true;
  if (startsWithSegment(normalized, "/404")) return true;
  if (normalized.startsWith("/setup")) return true;
  if (startsWithSegment(normalized, "/sos")) return true;
  if (startsWithSegment(normalized, "/console")) return true;
  if (startsWithSegment(normalized, "/mcp/authorize")) return true;
  if (startsWithSegment(normalized, "/gateway/mcp/authorize")) return true;
  if (startsWithSegment(normalized, "/shared")) return true;
  if (startsWithSegment(normalized, "/review")) return true;
  if (startsWithSegment(normalized, "/billing")) return true;
  return false;
}

/**
 * Top-level product section to persist for a route, or null when the route is
 * transient, outside the dashboard shell, or an unavailable/closed Console view.
 */
export function recordableProductForPath(
  pathname = "",
  { consoleOpen = false } = {},
) {
  const normalized = normalizePathname(pathname);
  if (!normalized || isTransientLandingPath(normalized)) return null;
  if (!startsWithSegment(normalized, DASHBOARD_ROOT)) return null;
  if (isConsolePath(normalized)) {
    return consoleOpen && omegaFlags.isOmegaConsoleEnabled?.()
      ? PRODUCT.OMEGA_CONSOLE
      : null;
  }
  if (isGatewayPath(normalized)) return PRODUCT.AI_GATEWAY;
  return PRODUCT.FUTURE_AGI;
}

export function rememberLastProductForPath(userId, pathname, options) {
  const product = recordableProductForPath(pathname, options);
  if (product) writeLastProduct(userId, product);
  return product;
}

/**
 * Synchronous post-login/root landing path when no explicit redirectUrl is set.
 * Defaults to Future AGI when unset, and routes through /dashboard/home only
 * when Omega Console admission/role checks are needed.
 */
export function resolveSectionLandingPath({
  isOSS = false,
  userId = null,
  omegaEnabled = false,
} = {}) {
  const id = normalizeUserId(userId);
  if (id) {
    const lastProduct = readLastProduct(id);
    if (lastProduct === PRODUCT.OMEGA_CONSOLE) {
      return omegaEnabled ? OMEGA_LANDING_ROOT : defaultLandingPath(isOSS);
    }
    if (lastProduct === PRODUCT.AI_GATEWAY) {
      return GATEWAY_LANDING_PATH;
    }
    return defaultLandingPath(isOSS);
  }
  if (omegaEnabled) return OMEGA_LANDING_ROOT;
  return defaultLandingPath(isOSS);
}

// Routes added by the shell. They are the only routes where the dashboard
// layout drops its 1200 px minimum width, so Future AGI pages keep their
// current behaviour. Settings -> Sandboxes is one of them: the Sandboxes tab
// added it, and its owners reach it from the Sandboxes page on a phone too.
const AGENT_INFRASTRUCTURE_ROOTS = [
  paths?.dashboard?.studio ?? "/dashboard/studio",
  paths?.dashboard?.deployments?.root ?? "/dashboard/deployments",
  paths?.dashboard?.sandboxes?.root ?? "/dashboard/sandboxes",
  "/dashboard/settings/sandboxes",
  paths?.dashboard?.hub?.root ?? "/dashboard/hub",
];

export function isAgentInfrastructurePath(pathname = "") {
  return AGENT_INFRASTRUCTURE_ROOTS.some((root) =>
    startsWithSegment(pathname, root),
  );
}

export function isOmegaShellPath(pathname = "") {
  return isConsolePath(pathname) || isAgentInfrastructurePath(pathname);
}

export function productForPath(pathname = "") {
  // With the console off its paths show the not-enabled page inside the
  // Future AGI shell, so the header says Future AGI, not a product that is
  // not running here.
  if (isConsolePath(pathname) && omegaFlags.isOmegaConsoleEnabled?.())
    return PRODUCT.OMEGA_CONSOLE;
  if (isGatewayPath(pathname)) return PRODUCT.AI_GATEWAY;
  return PRODUCT.FUTURE_AGI;
}

// The last Future AGI page, kept in memory per authenticated user ID so
// "Future AGI" in the switcher returns the user to where they were before
// opening the Console or the AI Gateway without leaking paths across accounts.
const ANONYMOUS_HOST_PATH_KEY = "";
const lastHostPaths = new Map();

function hostPathKey(userId) {
  return normalizeUserId(userId) ?? ANONYMOUS_HOST_PATH_KEY;
}

export function rememberHostPath(pathname, userId = null) {
  if (
    !pathname ||
    isTransientLandingPath(pathname) ||
    isConsolePath(pathname) ||
    isGatewayPath(pathname)
  ) {
    return;
  }
  if (!startsWithSegment(pathname, "/dashboard")) return;
  lastHostPaths.set(hostPathKey(userId), pathname);
}

export function hostReturnPath(userId = null) {
  return lastHostPaths.get(hostPathKey(userId)) || FALLBACK_HOST_PATH;
}

export function resetHostPathForTests() {
  lastHostPaths.clear();
}

export function pathForProduct(productId, userId = null) {
  if (productId === PRODUCT.OMEGA_CONSOLE) return CONSOLE_ROOT;
  if (productId === PRODUCT.AI_GATEWAY) return GATEWAY_ROOT;
  return hostReturnPath(userId);
}
