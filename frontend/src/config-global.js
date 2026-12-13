import { paths } from "src/routes/paths";

// API
// ----------------------------------------------------------------------

// Frontend hostname → API hostname
const API_HOST_MAP = {
  "app.futureagi.com": "https://api.futureagi.com",
  "www.futureagi.com": "https://api.futureagi.com",
  "dev.futureagi.com": "https://dev.api.futureagi.com",
  "us.futureagi.com": "https://api-us.futureagi.com",
  "eu.futureagi.com": "https://api-eu.futureagi.com",
};

// A page served from this machine: the dev default API is on it too.
const LOCAL_HOSTNAMES = new Set(["localhost", "127.0.0.1", "[::1]", "0.0.0.0"]);

export function apiHostFor({ runtime, buildHost, hostname, origin, dev }) {
  if (runtime?.VITE_HOST_API)
    return { host: runtime.VITE_HOST_API, missing: false };
  if (buildHost) return { host: buildHost, missing: false };
  if (API_HOST_MAP[hostname])
    return { host: API_HOST_MAP[hostname], missing: false };
  if (runtime === undefined && !dev && !LOCAL_HOSTNAMES.has(hostname))
    return { host: origin, missing: true };
  return { host: "http://localhost:8000", missing: false };
}

const API = apiHostFor({
  runtime:
    typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined,
  buildHost: import.meta.env.VITE_HOST_API,
  hostname: window.location.hostname,
  origin: window.location.origin,
  dev: Boolean(import.meta.env.DEV),
});

function resolveHelpLink() {
  // Runtime > build-time. Empty in OSS images unless the operator sets
  // VITE_HELP_LINK, which is why OSS callers need their own fallback.
  const runtime =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  const link = runtime.VITE_HELP_LINK || import.meta.env.VITE_HELP_LINK || "";
  return link.trim();
}

// Runtime > build-time, like VITE_HOST_API, so an image built without the key
// still gets one from docker-entrypoint.sh. A public site key, not a secret.
export function resolveGoogleSiteKey(
  runtime = (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) ||
    {},
  env = import.meta.env,
) {
  const key = runtime.VITE_GOOGLE_SITE_KEY || env.VITE_GOOGLE_SITE_KEY || "";
  return key.trim();
}

function readRuntimeString(name, buildValue) {
  const runtime =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  const value = runtime[name];
  // Container bootstrap emits empty strings for unset variables. Whitespace
  // also falls through, but preserve the bytes of a nonblank licence string.
  return typeof value === "string" && value.trim() ? value : buildValue;
}

// Runtime > build-time, so self-hosted images can receive an AG Grid license
// key via container env (docker-entrypoint.sh) without rebuilding the bundle.
export function resolveAgGridLicenseKey(
  runtime = (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) ||
    {},
  env = import.meta.env,
) {
  const key =
    runtime.VITE_AG_GRID_LICENSE_KEY || env.VITE_AG_GRID_LICENSE_KEY || "";
  return typeof key === "string" ? key.trim() : "";
}

export function resolveContainerImageWorldsEnabled() {
  // Runtime > build-time; defaults to false until hosted sandbox execution ships.
  const runtime =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  const raw =
    runtime.VITE_CONTAINER_IMAGE_WORLDS_ENABLED !== undefined
      ? runtime.VITE_CONTAINER_IMAGE_WORLDS_ENABLED
      : import.meta.env.VITE_CONTAINER_IMAGE_WORLDS_ENABLED;
  return (
    String(raw ?? "")
      .trim()
      .toLowerCase() === "true"
  );
}

function resolveDeployControlPlane() {
  const raw = readRuntimeString(
    "VITE_OMEGA_DEPLOY_CONTROL_PLANE",
    import.meta.env.VITE_OMEGA_DEPLOY_CONTROL_PLANE,
  );
  if (typeof raw !== "string") return "";
  const value = raw.trim();
  // This is a URL, not a rollout flag. Invalid runtime values suppress the
  // optional direct-deploy command instead of using a compiled endpoint.
  if (!/^https?:\/\//i.test(value)) return "";
  try {
    const parsed = new URL(value);
    return parsed.protocol === "https:" || parsed.protocol === "http:"
      ? value.replace(/\/+$/, "")
      : "";
  } catch {
    return "";
  }
}

export const HOST_API = API.host;
/** A Vite dev build (the dev server): its loopback HOST_API is the dev default. */
export const DEV_BUILD = Boolean(import.meta.env.DEV);
/** /config.js did not load, so the API address is unknown (see apiHostFor). */
export const RUNTIME_CONFIG_MISSING = API.missing;
export const HELP_LINK = resolveHelpLink();
export const AG_GRID_LICENSE_KEY = readRuntimeString(
  "VITE_AG_GRID_LICENSE_KEY",
  import.meta.env.VITE_AG_GRID_LICENSE_KEY,
);
export const OMEGA_DEPLOY_CONTROL_PLANE = resolveDeployControlPlane();
export const CONTAINER_IMAGE_WORLDS_ENABLED =
  resolveContainerImageWorldsEnabled();
export const GENERATE_LINK = import.meta.env.VITE_GENERATE_LINK;
export const ASSETS_API = import.meta.env.VITE_ASSETS_API;
export const CURRENT_ENVIRONMENT = import.meta.env.VITE_ENVIRONMENT;
export const REACT_QUERY_DEVTOOLS_ENABLED =
  import.meta.env.VITE_REACT_QUERY_DEVTOOLS_ENABLED !== "false";
export const GOOGLE_SITE_KEY = resolveGoogleSiteKey();
export const SENTRY_DSN = import.meta.env.VITE_SENTRY_DSN;
// Runtime > build-time. docker-entrypoint.sh writes these to /config.js only
// when the container sets them, so a deployment that does not keeps its build's
// PostHog project; the E2E PostHog cohort sets them to the flags mock.
export const POSTHOG_KEY = readRuntimeString(
  "VITE_POSTHOG_KEY",
  import.meta.env.VITE_POSTHOG_KEY,
);
export const POSTHOG_HOST = readRuntimeString(
  "VITE_POSTHOG_HOST",
  import.meta.env.VITE_POSTHOG_HOST,
);

export const GOOGLE_ADS_ID = import.meta.env.VITE_GOOGLE_ADS_ID;
export const GOOGLE_ADS_SIGNUP_LABEL = import.meta.env
  .VITE_GOOGLE_ADS_SIGNUP_LABEL;
export const GOOGLE_ADS_ENABLED = import.meta.env.VITE_GOOGLE_ADS_ENABLED;
export const GA_ID = import.meta.env.VITE_GA_ID;

export const REDDIT_PIXEL_ID = import.meta.env.VITE_REDDIT_PIXEL_ID;
export const REDDIT_ADS_ENABLED = import.meta.env.VITE_REDDIT_ADS_ENABLED;

export const TWITTER_PIXEL_ID = import.meta.env.VITE_TWITTER_PIXEL_ID;
export const TWITTER_ADS_ENABLED = import.meta.env.VITE_TWITTER_ADS_ENABLED;

export const AD_CONVERSION_VALUE = (() => {
  const n = Number(import.meta.env.VITE_AD_CONVERSION_VALUE);
  return Number.isFinite(n) ? n : undefined;
})();
export const AD_CONVERSION_CURRENCY = import.meta.env
  .VITE_AD_CONVERSION_CURRENCY;

export const FIREBASE_API = {
  apiKey: import.meta.env.VITE_FIREBASE_API_KEY,
  authDomain: import.meta.env.VITE_FIREBASE_AUTH_DOMAIN,
  projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID,
  storageBucket: import.meta.env.VITE_FIREBASE_STORAGE_BUCKET,
  messagingSenderId: import.meta.env.VITE_FIREBASE_MESSAGING_SENDER_ID,
  appId: import.meta.env.VITE_FIREBASE_APPID,
  measurementId: import.meta.env.VITE_FIREBASE_MEASUREMENT_ID,
};

export const AMPLIFY_API = {
  userPoolId: import.meta.env.VITE_AWS_AMPLIFY_USER_POOL_ID,
  userPoolWebClientId: import.meta.env.VITE_AWS_AMPLIFY_USER_POOL_WEB_CLIENT_ID,
  region: import.meta.env.VITE_AWS_AMPLIFY_REGION,
};

export const AUTH0_API = {
  clientId: import.meta.env.VITE_AUTH0_CLIENT_ID,
  domain: import.meta.env.VITE_AUTH0_DOMAIN,
  callbackUrl: import.meta.env.VITE_AUTH0_CALLBACK_URL,
};

export const MAPBOX_API = import.meta.env.VITE_MAPBOX_API;

// ROOT PATH AFTER LOGIN SUCCESSFUL
export const PATH_AFTER_LOGIN = paths.dashboard.falconAI; // as '/dashboard/falcon-ai'
