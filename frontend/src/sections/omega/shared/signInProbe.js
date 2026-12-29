import { useEffect, useState } from "react";

const DEFAULT_OMEGA_API_BASE = "/omega/api";
const BASE_RE = /^(?:\/[A-Za-z0-9_-]+)+$/;
const DEFAULT_TIMEOUT_MS = 4000;

export const SIGN_IN_EXPIRED_TITLE = "Your sign-in to this site has expired";
export const SIGN_IN_EXPIRED_DESCRIPTION =
  "Reload the page to sign in again. If this comes back after a reload, ask your administrator to check the sign-in for this site.";
export const SIGN_IN_EXPIRED_ACTION = "Reload page";

export const HEALTHZ_PROBE = Object.freeze({
  EXPIRED: "expired",
  LIVE: "live",
  DOWN: "down",
  SILENT: "silent",
});

const defaultInFlight = new Map();
const customInFlight = new WeakMap();

function defaultFetch(...args) {
  return globalThis.fetch(...args);
}

function resolveHealthzUrl({ url, basePath } = {}) {
  if (typeof url === "string" && url) return url;
  const candidate = basePath ?? import.meta.env?.VITE_OMEGA_API_BASE;
  const root =
    typeof candidate === "string" && BASE_RE.test(candidate)
      ? candidate
      : DEFAULT_OMEGA_API_BASE;
  return `${root}/healthz`;
}

/**
 * The Omega gateway answers GET <base>/healthz itself with 200 JSON, so a
 * redirect, 401 or 403 on that path comes from a sign-in proxy in front of it.
 */
export function isSignInProxyResponse(response) {
  if (!response) return false;
  if (response.type === "opaqueredirect") return true;
  const status = response.status;
  if (typeof status === "number" && status >= 300 && status < 400) return true;
  return status === 401 || status === 403;
}

async function classifyHealthzResponse(response) {
  if (!response) return HEALTHZ_PROBE.SILENT;
  if (isSignInProxyResponse(response)) return HEALTHZ_PROBE.EXPIRED;
  if (response.type === "error" || response.status === 0) {
    return HEALTHZ_PROBE.SILENT;
  }
  if (response.status === 429 || response.status >= 500) {
    return HEALTHZ_PROBE.SILENT;
  }
  if (!response.ok) return HEALTHZ_PROBE.DOWN;
  try {
    const type = (response.headers?.get?.("content-type") || "").toLowerCase();
    if (!type.includes("json") || typeof response.json !== "function") {
      return HEALTHZ_PROBE.DOWN;
    }
    const body = await response.json();
    return body?.live === true ? HEALTHZ_PROBE.LIVE : HEALTHZ_PROBE.DOWN;
  } catch (error) {
    if (error instanceof SyntaxError || error?.name === "SyntaxError") {
      return HEALTHZ_PROBE.DOWN;
    }
    return HEALTHZ_PROBE.SILENT;
  }
}

function inFlightMapFor(fetchImpl) {
  if (!fetchImpl || fetchImpl === defaultFetch) return defaultInFlight;
  let map = customInFlight.get(fetchImpl);
  if (!map) {
    map = new Map();
    customInFlight.set(fetchImpl, map);
  }
  return map;
}

/**
 * Ask <base>/healthz with `redirect: "manual"` and `credentials: "same-origin"`
 * and classify the answer: expired sign-in proxy, live gateway, non-gateway
 * answer, or no answer. Coalesces concurrent checks for the same (fetchImpl,
 * url). Never rejects.
 */
export function probeSignInHealthz({
  fetchImpl = defaultFetch,
  basePath,
  url,
  timeoutMs = DEFAULT_TIMEOUT_MS,
} = {}) {
  const targetUrl = resolveHealthzUrl({ url, basePath });
  const map = inFlightMapFor(fetchImpl);
  const existing = map.get(targetUrl);
  if (existing) return existing;

  const promise = new Promise((resolve) => {
    let done = false;
    let timer = null;
    const finish = (outcome) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve(outcome);
    };
    const controller =
      typeof AbortController === "function" ? new AbortController() : null;
    timer = setTimeout(() => {
      controller?.abort();
      finish(HEALTHZ_PROBE.SILENT);
    }, timeoutMs);
    try {
      Promise.resolve(
        fetchImpl(targetUrl, {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          redirect: "manual",
          ...(controller ? { signal: controller.signal } : {}),
        }),
      )
        .then(
          (response) =>
            done ? HEALTHZ_PROBE.SILENT : classifyHealthzResponse(response),
          () => HEALTHZ_PROBE.SILENT,
        )
        .then(finish, () => finish(HEALTHZ_PROBE.SILENT));
    } catch {
      finish(HEALTHZ_PROBE.SILENT);
    }
  }).finally(() => {
    if (map.get(targetUrl) === promise) map.delete(targetUrl);
  });

  map.set(targetUrl, promise);
  return promise;
}

/**
 * Ask <base>/healthz with `redirect: "manual"` and `credentials: "same-origin"`
 * to distinguish an expired sign-in proxy session from an unreachable server.
 * Coalesces concurrent checks for the same (fetchImpl, url). Never rejects.
 */
export function checkSignInExpired(options) {
  return probeSignInHealthz(options).then(
    (outcome) => outcome === HEALTHZ_PROBE.EXPIRED,
  );
}

/**
 * While `active` is true, asks checkSignInExpired() once and returns whether a
 * sign-in proxy stopped the request. Resets whenever `active` becomes false.
 */
export function useSignInExpiredCheck(active, options) {
  const [expired, setExpired] = useState(false);
  const url = options?.url;
  const basePath = options?.basePath;
  const fetchImpl = options?.fetchImpl;
  useEffect(() => {
    if (!active) {
      setExpired(false);
      return undefined;
    }
    let cancelled = false;
    checkSignInExpired({
      ...(fetchImpl ? { fetchImpl } : {}),
      ...(basePath ? { basePath } : {}),
      ...(url ? { url } : {}),
    }).then((result) => {
      if (!cancelled && result) setExpired(true);
    });
    return () => {
      cancelled = true;
    };
  }, [active, fetchImpl, basePath, url]);
  return active && expired;
}

/** Tests only: clear in-flight default deduplication entries. */
export function resetSignInProbe() {
  defaultInFlight.clear();
}
