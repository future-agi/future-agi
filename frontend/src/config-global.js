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

function resolveApiHost() {
  // Runtime > build-time > hostname map > dev default. See frontend/docker-entrypoint.sh.
  const runtime =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  if (runtime.VITE_HOST_API) return runtime.VITE_HOST_API;
  if (import.meta.env.VITE_HOST_API) return import.meta.env.VITE_HOST_API;
  return API_HOST_MAP[window.location.hostname] || "http://localhost:8000";
}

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

const OMEGA_ON_VALUES = new Set(["1", "true", "on", "yes"]);
const OMEGA_OFF_VALUES = new Set(["0", "false", "off", "no"]);

// Runtime > build-time, matching VITE_HOST_API and VITE_GOOGLE_SITE_KEY so
// operators can turn Omega on or off via container env without rebuilding the
// frontend image. Returns "on", "off", or "auto" (unset -> follow /omega/api/healthz).
export function resolveOmegaConsoleSwitch(
  runtime = (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) ||
    {},
  env = import.meta.env,
) {
  const runtimeRaw = runtime?.VITE_OMEGA_CONSOLE;
  const raw =
    runtimeRaw !== undefined && runtimeRaw !== null && String(runtimeRaw).trim() !== ""
      ? runtimeRaw
      : env?.VITE_OMEGA_CONSOLE;
  if (raw === undefined || raw === null) return "auto";
  const normalized = String(raw).trim().toLowerCase();
  if (OMEGA_ON_VALUES.has(normalized)) return "on";
  if (OMEGA_OFF_VALUES.has(normalized)) return "off";
  return "auto";
}

export function isOmegaConsoleEnabled(runtime, env) {
  return resolveOmegaConsoleSwitch(runtime, env) === "on";
}

export function resolveOmegaConsoleUrl(
  runtime = (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) ||
    {},
  env = import.meta.env,
) {
  const url =
    runtime?.VITE_OMEGA_CONSOLE_URL || env?.VITE_OMEGA_CONSOLE_URL || "";
  return String(url).trim();
}

export const HOST_API = resolveApiHost();
export const HELP_LINK = resolveHelpLink();
export const CONTAINER_IMAGE_WORLDS_ENABLED =
  resolveContainerImageWorldsEnabled();
export const GENERATE_LINK = import.meta.env.VITE_GENERATE_LINK;
export const ASSETS_API = import.meta.env.VITE_ASSETS_API;
export const CURRENT_ENVIRONMENT = import.meta.env.VITE_ENVIRONMENT;
export const REACT_QUERY_DEVTOOLS_ENABLED =
  import.meta.env.VITE_REACT_QUERY_DEVTOOLS_ENABLED !== "false";
export const GOOGLE_SITE_KEY = resolveGoogleSiteKey();
export const SENTRY_DSN = import.meta.env.VITE_SENTRY_DSN;
export const POSTHOG_KEY = import.meta.env.VITE_POSTHOG_KEY;
export const POSTHOG_HOST = import.meta.env.VITE_POSTHOG_HOST;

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
