import { useCallback, useEffect, useRef, useState } from "react";

import { gatewayProbeUrl } from "src/sections/omega/shell/gatewayProbe";

const TIMEOUT_MS = 5000;

/**
 * Whether this install runs an Omega gateway at all, from the same health
 * path the app's gateway probe reads (`<base>/healthz`):
 *   "absent"  a 2xx JSON answer `{ "live": false }`: the deployment's own edge
 *             says no gateway runs here (the documented Standalone install,
 *             deploy/standalone/nginx.conf). A confirmed install fact.
 *   "present" a 2xx JSON answer `{ "live": true }`.
 *   "unknown" anything else (network failure, timeout, HTML, other status):
 *             proves nothing, so callers keep their usual failure handling.
 * Never rejects.
 */
export async function askOmegaInstall({
  fetchImpl = (...args) => globalThis.fetch(...args),
  url = gatewayProbeUrl(),
  timeoutMs = TIMEOUT_MS,
} = {}) {
  const controller =
    typeof AbortController === "function" ? new AbortController() : null;
  const timer = setTimeout(() => controller?.abort(), timeoutMs);
  try {
    const response = await fetchImpl(url, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" },
      ...(controller ? { signal: controller.signal } : {}),
    });
    if (!response?.ok) return "unknown";
    const type = response.headers?.get?.("content-type") || "";
    if (!type.toLowerCase().includes("json")) return "unknown";
    const body = await response.json();
    if (body?.live === false) return "absent";
    if (body?.live === true) return "present";
    return "unknown";
  } catch {
    return "unknown";
  } finally {
    clearTimeout(timer);
  }
}

/**
 * `{ state, checkedAt, recheck }` for `askOmegaInstall`, asked while `active`.
 * `state` is "idle" (not asked), "checking", "absent", "present" or
 * "unknown". A settled answer stays while a recheck is in flight.
 */
export function useOmegaInstall(active, ask = askOmegaInstall) {
  const [status, setStatus] = useState({ state: "idle", checkedAt: null });
  const generation = useRef(0);
  const recheck = useCallback(async () => {
    generation.current += 1;
    const mine = generation.current;
    setStatus((prev) =>
      prev.state === "idle" ? { state: "checking", checkedAt: null } : prev,
    );
    const state = await ask();
    const next = { state, checkedAt: Date.now() };
    if (mine === generation.current) setStatus(next);
    return next;
  }, [ask]);
  useEffect(() => {
    if (active) recheck();
    return () => {
      generation.current += 1;
    };
  }, [active, recheck]);
  return { ...status, recheck };
}
