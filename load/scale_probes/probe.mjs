// Record-only Playwright hold-phase browser probe for scale runs.
// Runs 1 sequential headless Chromium context (trace/video off) on core 7,
// measures in-page main-content and first-click timing, and writes scale-probes/1 JSON.
import { randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { isIP } from "node:net";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const PROBES_SCHEMA = "scale-probes/1";
export const DEFAULT_FRONTEND_URL = "http://frontend:8080";
export const KNOWN_JOURNEYS = new Set([
  "j1",
  "j2",
  "j3",
  "j4",
  "j5",
  "j6",
  "j7",
  "smoke",
]);

const SINGLE_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const DNS_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const NUMERIC_HOST_RE = /^(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)$/;
const SAFE_SUFFIXES = [".local", ".internal", ".invalid", ".localhost"];
const BLOCKED_SINGLE_LABELS = new Set([
  "prod",
  "production",
  "staging",
  "dev",
  "metadata",
  "instance-data",
]);

function isSafeIPv4(ip) {
  const parts = ip.split(".").map((part) => Number(part));
  if (parts.length !== 4 || parts.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) {
    return false;
  }
  const [a, b] = parts;
  if (a === 127) return true;
  if (a === 10) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  return false;
}

function parseIPv6Hextets(ip) {
  const lower = ip.toLowerCase().split("%")[0];
  let work = lower;
  const lastColon = work.lastIndexOf(":");
  if (lastColon !== -1 && work.slice(lastColon + 1).includes(".")) {
    const v4Parts = work.slice(lastColon + 1).split(".").map((n) => Number(n));
    if (v4Parts.length !== 4 || v4Parts.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) {
      return null;
    }
    const hi = ((v4Parts[0] << 8) | v4Parts[1]).toString(16);
    const lo = ((v4Parts[2] << 8) | v4Parts[3]).toString(16);
    work = `${work.slice(0, lastColon + 1)}${hi}:${lo}`;
  }
  const halves = work.split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  const missing = 8 - (left.length + right.length);
  if ((halves.length === 1 && missing !== 0) || (halves.length === 2 && missing < 0)) {
    return null;
  }
  const full = [...left, ...Array(Math.max(0, missing)).fill("0"), ...right];
  if (full.length !== 8) return null;
  const hextets = full.map((h) => (/^[0-9a-f]{1,4}$/.test(h) ? parseInt(h, 16) : -1));
  if (hextets.some((h) => h < 0 || h > 0xffff)) return null;
  return hextets;
}

function isSafeIPv6(ip) {
  const h = parseIPv6Hextets(ip);
  if (!h) return false;
  // Block AWS IMDSv2 fd00:ec2::254 explicitly.
  if (
    h[0] === 0xfd00 &&
    h[1] === 0x0ec2 &&
    h[2] === 0 &&
    h[3] === 0 &&
    h[4] === 0 &&
    h[5] === 0 &&
    h[6] === 0 &&
    h[7] === 0x0254
  ) {
    return false;
  }
  // Loopback ::1
  if (h.slice(0, 7).every((x) => x === 0) && h[7] === 1) return true;
  // IPv4-mapped ::ffff:a.b.c.d
  if (h.slice(0, 5).every((x) => x === 0) && h[5] === 0xffff) {
    const mapped = `${(h[6] >> 8) & 0xff}.${h[6] & 0xff}.${(h[7] >> 8) & 0xff}.${h[7] & 0xff}`;
    return isSafeIPv4(mapped);
  }
  // Unique local fc00::/7 only (excludes link-local fe80::/10 and reserved fc::1).
  return (h[0] & 0xfe00) === 0xfc00;
}

export function isSafeTargetHost(host) {
  if (typeof host !== "string") return false;
  let cleaned = host.trim().toLowerCase().replace(/\.$/, "");
  if (cleaned.startsWith("[") && cleaned.endsWith("]")) {
    cleaned = cleaned.slice(1, -1);
  }
  if (!cleaned) return false;
  const ipKind = isIP(cleaned);
  if (ipKind === 4) return isSafeIPv4(cleaned);
  if (ipKind === 6) return isSafeIPv6(cleaned);
  if (cleaned.includes("futureagi.com")) return false;
  if (cleaned === "metadata.google.internal" || cleaned.endsWith(".google.internal")) {
    return false;
  }
  if (cleaned === "localhost") return true;
  if (!cleaned.includes(".")) {
    if (NUMERIC_HOST_RE.test(cleaned)) return false;
    return SINGLE_LABEL_RE.test(cleaned) && !BLOCKED_SINGLE_LABELS.has(cleaned);
  }
  if (!SAFE_SUFFIXES.some((suffix) => cleaned.endsWith(suffix))) return false;
  return cleaned.split(".").every((label) => DNS_LABEL_RE.test(label));
}

export function validateTargetUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    throw new Error("target URL must be a non-empty http(s) URL");
  }
  const trimmed = rawUrl.trim();
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(`invalid target URL: ${rawUrl}`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`target URL must be http or https: ${rawUrl}`);
  }
  const authority = trimmed.slice(`${parsed.protocol}//`.length).split(/[/?#]/, 1)[0];
  if (parsed.username || parsed.password || authority.includes("@")) {
    throw new Error("target URL must not contain embedded credentials");
  }
  if (parsed.search || parsed.hash) {
    throw new Error("target URL must not contain query parameters or fragments");
  }
  if (!isSafeTargetHost(parsed.hostname)) {
    throw new Error(`refusing unsafe target host ${parsed.hostname}`);
  }
  const pathPart = parsed.pathname === "/" ? "" : parsed.pathname.replace(/\/+$/, "");
  return `${parsed.origin}${pathPart}`;
}

export function isAllowedBrowserUrl(reqUrl) {
  if (typeof reqUrl !== "string" || !reqUrl) return false;
  if (reqUrl === "about:blank" || reqUrl.startsWith("data:") || reqUrl.startsWith("blob:")) {
    return true;
  }
  try {
    const parsed = new URL(reqUrl);
    if (
      (parsed.protocol === "http:" ||
        parsed.protocol === "https:" ||
        parsed.protocol === "ws:" ||
        parsed.protocol === "wss:") &&
      isSafeTargetHost(parsed.hostname)
    ) {
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

export async function verifyScaleStackTarget(baseUrl, { fetchImpl = globalThis.fetch } = {}) {
  const safeFrontend = validateTargetUrl(baseUrl);
  const cfgResp = await fetchImpl(`${safeFrontend}/config.js`, { redirect: "manual" });
  if (!cfgResp.ok) {
    throw new Error(`scale marker check failed: ${safeFrontend}/config.js returned HTTP ${cfgResp.status}`);
  }
  const cfgText = await cfgResp.text();
  const hostMatch = cfgText.match(/VITE_HOST_API["']?\s*[:=]\s*["']([^"']+)["']/);
  if (!hostMatch) {
    throw new Error("scale marker check failed: VITE_HOST_API not found in frontend /config.js");
  }
  const safeBackend = validateTargetUrl(hostMatch[1]);
  const markerResp = await fetchImpl(`${safeBackend}/e2e/scale-marker/`, { redirect: "manual" });
  if (!markerResp.ok) {
    throw new Error(`scale marker check failed: ${safeBackend}/e2e/scale-marker/ returned HTTP ${markerResp.status}`);
  }
  let payload;
  try {
    payload = await markerResp.json();
  } catch {
    throw new Error("scale marker check failed: /e2e/scale-marker/ did not return JSON");
  }
  if (!payload || payload.scale_stack !== true) {
    throw new Error("scale marker check failed: /e2e/scale-marker/ did not confirm scale_stack=true");
  }
  return { frontendUrl: safeFrontend, backendUrl: safeBackend };
}

export function percentile(values, pct) {
  if (!Array.isArray(values) || values.length === 0) return 0;
  const ordered = values
    .map((v) => Number(v))
    .filter((v) => Number.isFinite(v) && v >= 0)
    .sort((a, b) => a - b);
  if (ordered.length === 0) return 0;
  if (ordered.length === 1) return Math.round(ordered[0] * 1000) / 1000;
  const pos = (pct / 100) * (ordered.length - 1);
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  const value = lo === hi ? ordered[lo] : ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo);
  return Math.round(value * 1000) / 1000;
}

export function loadRoutes(routesPath) {
  const defaultPath = join(dirname(fileURLToPath(import.meta.url)), "routes.json");
  return JSON.parse(readFileSync(routesPath || defaultPath, "utf8"));
}

export function resolveRoute(journey, routesConfig, manifest = null) {
  if (!KNOWN_JOURNEYS.has(journey)) {
    throw new Error(`unknown journey: ${journey}`);
  }
  const entry = routesConfig[journey];
  if (!entry || typeof entry.route !== "string") {
    throw new Error(`no route configured for journey ${journey}`);
  }
  let route = entry.route;
  if (route.includes("{environment_id}")) {
    const firstOrg = Array.isArray(manifest?.orgs) ? manifest.orgs[0] : null;
    const envId = firstOrg?.harness_environment_id;
    if (envId) {
      route = route.replace("{environment_id}", encodeURIComponent(String(envId)));
    } else if (entry.fallback_route) {
      route = entry.fallback_route;
    } else {
      throw new Error(`missing environment_id for journey ${journey}`);
    }
  }
  return {
    ...entry,
    route,
  };
}

export function buildStorageState(origin, authSeed) {
  const safeOrigin = validateTargetUrl(origin);
  return {
    cookies: [],
    origins: [
      {
        origin: safeOrigin,
        localStorage: [
          { name: "accessToken", value: String(authSeed.access_token || "") },
          { name: "refreshToken", value: String(authSeed.refresh_token || "") },
          { name: "rememberMe", value: "true" },
        ],
      },
    ],
  };
}

export function extractSessionSeed(manifest) {
  const firstOrg = Array.isArray(manifest?.orgs) ? manifest.orgs[0] : null;
  if (!firstOrg) return null;
  return {
    access_token: String(firstOrg.access_token || ""),
    refresh_token: String(firstOrg.refresh_token || ""),
    organization_id: String(firstOrg.organization_id || ""),
    workspace_id: String(firstOrg.workspace_id || ""),
  };
}

export function buildProbesResult({
  journey,
  route,
  mainContentMs,
  firstClickMs,
  pageErrors,
}) {
  if (!KNOWN_JOURNEYS.has(journey)) {
    throw new Error(`unknown journey: ${journey}`);
  }
  if (typeof route !== "string" || !route) {
    throw new Error("route must be a non-empty string");
  }
  const probeCount = Array.isArray(mainContentMs) ? mainContentMs.length : 0;
  return {
    schema: PROBES_SCHEMA,
    journey,
    route,
    probe_count: probeCount,
    main_content_p95_ms: percentile(mainContentMs, 95),
    first_click_p95_ms: percentile(firstClickMs, 95),
    page_errors: Math.max(0, Math.trunc(Number(pageErrors) || 0)),
  };
}

export function writeJsonAtomic(outPath, payload) {
  const resolved = resolve(outPath);
  mkdirSync(dirname(resolved), { recursive: true });
  const tmpPath = join(
    dirname(resolved),
    `.probes.${process.pid}.${randomUUID().slice(0, 8)}.tmp`,
  );
  writeFileSync(tmpPath, `${JSON.stringify(payload, null, 2)}\n`, "utf8");
  renameSync(tmpPath, resolved);
}

export async function runProbeLoop(driver, options) {
  const {
    journey,
    route,
    durationSeconds = 110,
    targetIterations = journey === "smoke" ? 2 : 25,
    clock = () => Date.now() / 1000,
    warmup = true,
  } = options;

  const parsedDuration = Number(durationSeconds);
  if (!Number.isFinite(parsedDuration) || parsedDuration <= 0) {
    throw new Error(`durationSeconds must be a positive number: ${durationSeconds}`);
  }
  const parsedTarget = Number(targetIterations);
  if (!Number.isInteger(parsedTarget) || parsedTarget <= 0) {
    throw new Error(`targetIterations must be a positive integer: ${targetIterations}`);
  }

  const startedAt = clock();
  const deadline = startedAt + Math.max(1, parsedDuration);

  if (warmup && clock() < deadline) {
    try {
      await driver.probeOnce({ warmup: true });
    } catch {
      // Warmup failures are non-fatal; record-only loop continues within deadline.
    }
  }

  const mainContentMs = [];
  const firstClickMs = [];
  let pageErrors = 0;

  while (mainContentMs.length < parsedTarget && clock() < deadline) {
    let sample;
    try {
      sample = await driver.probeOnce({ warmup: false });
    } catch {
      pageErrors += 1;
      continue;
    }
    if (sample && Number.isFinite(sample.mainContentMs) && sample.mainContentMs >= 0) {
      mainContentMs.push(sample.mainContentMs);
    }
    if (sample && Number.isFinite(sample.firstClickMs) && sample.firstClickMs >= 0) {
      firstClickMs.push(sample.firstClickMs);
    }
    pageErrors += Math.max(0, Math.trunc(Number(sample?.pageErrors) || 0));
  }

  return buildProbesResult({
    journey,
    route,
    mainContentMs,
    firstClickMs,
    pageErrors,
  });
}

// Script injected before page code runs so Event Timing and LCP observers attach
// before navigation settles, avoiding CDP actionability timing jitter.
export function buildInitObserverScript(sessionSeed) {
  return (seed) => {
    if (seed) {
      if (seed.access_token) localStorage.setItem("accessToken", seed.access_token);
      if (seed.refresh_token) localStorage.setItem("refreshToken", seed.refresh_token);
      localStorage.setItem("rememberMe", "true");
      if (seed.organization_id) sessionStorage.setItem("organizationId", seed.organization_id);
      if (seed.workspace_id) sessionStorage.setItem("workspaceId", seed.workspace_id);
    }
    window.__scaleProbeState = { lcpMs: null, eventDurations: [] };
    try {
      const lcpObserver = new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          window.__scaleProbeState.lcpMs = entry.startTime;
        }
      });
      lcpObserver.observe({ type: "largest-contentful-paint", buffered: true });
    } catch {
      // Older or restricted contexts fall back to route-ready mark.
    }
    try {
      const eventObserver = new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (entry.name === "click" || entry.name === "pointerdown") {
            window.__scaleProbeState.eventDurations.push(entry.duration);
          }
        }
      });
      eventObserver.observe({ type: "event", buffered: true, durationThreshold: 0 });
    } catch {
      // Double-rAF fallback below covers environments without Event Timing.
    }
  };
}

const MAX_SAFE_REDIRECT_HOPS = 5;
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);
const REDIRECT_STRIP_HEADERS = new Set([
  "host",
  "cookie",
  "content-length",
  "content-type",
  "content-encoding",
  "content-language",
  "content-location",
]);

function buildRedirectHopHeaders(rawHeaders, fromUrl, toUrl) {
  const out = {};
  if (!rawHeaders || typeof rawHeaders !== "object") {
    return out;
  }
  let sameOrigin = false;
  try {
    sameOrigin = new URL(fromUrl).origin === new URL(toUrl).origin;
  } catch {
    sameOrigin = false;
  }
  for (const [k, v] of Object.entries(rawHeaders)) {
    const lower = k.toLowerCase();
    if (lower.startsWith(":") || REDIRECT_STRIP_HEADERS.has(lower)) {
      continue;
    }
    if (!sameOrigin && (lower === "authorization" || lower === "proxy-authorization")) {
      continue;
    }
    out[k] = v;
  }
  return out;
}

export async function closeBrowserResources({ browser, context, page }) {
  const pages = typeof context?.pages === "function" ? context.pages() : page ? [page] : [];
  for (const p of pages) {
    await Promise.resolve(p?.close?.()).catch(() => {});
  }
  await Promise.resolve(context?.unrouteAll?.({ behavior: "ignoreErrors" })).catch(() => {});
  await Promise.resolve(context?.close?.()).catch(() => {});
  await Promise.resolve(browser?.close?.()).catch(() => {});
}

export async function installBrowserGuards(context) {
  const safeDispose = (resp) => Promise.resolve(resp?.dispose?.()).catch(() => {});
  const safeAbort = (route, reason) => Promise.resolve(route.abort(reason)).catch(() => {});

  await context.route("**/*", async (route) => {
    try {
      const req = route.request();
      let currentUrl = req.url();
      let currentMethod = typeof req.method === "function" ? req.method().toUpperCase() : "GET";
      let currentHeaders = typeof req.headers === "function" ? req.headers() : {};
      const hasRequestBody = Boolean(
        typeof req.postDataBuffer === "function"
          ? req.postDataBuffer()
          : typeof req.postData === "function"
            ? req.postData()
            : null,
      );
      if (!isAllowedBrowserUrl(currentUrl)) {
        return safeAbort(route, "blockedbyclient");
      }
      if (!currentUrl.startsWith("http://") && !currentUrl.startsWith("https://")) {
        return Promise.resolve(route.continue()).catch(() => {});
      }

      for (let hops = 0; ; hops++) {
        let response;
        try {
          if (hops === 0) {
            response = await route.fetch({ maxRedirects: 0 });
          } else if (typeof context?.request?.fetch === "function") {
            response = await context.request.fetch(currentUrl, {
              method: currentMethod,
              headers: currentHeaders,
              maxRedirects: 0,
            });
          } else if (!hasRequestBody) {
            response = await route.fetch({
              url: currentUrl,
              method: currentMethod,
              headers: currentHeaders,
              maxRedirects: 0,
            });
          } else {
            return safeAbort(route, "blockedbyclient");
          }
        } catch {
          return safeAbort(route, "failed");
        }
        const status = response.status();
        const headers = response.headers() || {};
        const location = headers.location || headers.Location;
        if (!REDIRECT_STATUSES.has(status) || !location) {
          try {
            await route.fulfill({ response });
          } catch {
            // Swallow closed-context/navigation-cancel races during fulfillment.
          } finally {
            await safeDispose(response);
          }
          return;
        }
        if (hops >= MAX_SAFE_REDIRECT_HOPS) {
          await safeDispose(response);
          return safeAbort(route, "blockedbyclient");
        }
        let resolved;
        try {
          resolved = new URL(location, currentUrl).href;
        } catch {
          await safeDispose(response);
          return safeAbort(route, "blockedbyclient");
        }
        if (
          !isAllowedBrowserUrl(resolved) ||
          (!resolved.startsWith("http://") && !resolved.startsWith("https://"))
        ) {
          await safeDispose(response);
          return safeAbort(route, "blockedbyclient");
        }
        if ((status === 307 || status === 308) && currentMethod !== "GET" && currentMethod !== "HEAD") {
          await safeDispose(response);
          return safeAbort(route, "blockedbyclient");
        }
        const nextMethod =
          status === 303
            ? "GET"
            : status === 301 || status === 302
              ? currentMethod === "HEAD"
                ? "HEAD"
                : "GET"
              : currentMethod;
        await safeDispose(response);
        currentHeaders = buildRedirectHopHeaders(currentHeaders, currentUrl, resolved);
        currentUrl = resolved;
        currentMethod = nextMethod;
      }
    } catch {
      // Swallow closed-context/navigation-cancel races during SPA teardown.
    }
  });
  await context.routeWebSocket("**/*", (ws) => {
    try {
      if (!isAllowedBrowserUrl(ws.url())) {
        Promise.resolve(ws.close()).catch(() => {});
        return;
      }
      ws.connectToServer();
    } catch {
      // Swallow teardown races when context closes mid-handshake.
    }
  });
}

async function createPlaywrightDriver({
  baseUrl,
  routeSpec,
  storageStatePath,
  sessionSeed,
  navigationTimeoutMs = 15000,
}) {
  const { chromium } = await import("playwright");
  const browser = await chromium.launch({ headless: true });
  const contextOptions = {
    viewport: { width: 1440, height: 900 },
    recordVideo: undefined,
    serviceWorkers: "block",
  };
  if (storageStatePath) {
    contextOptions.storageState = storageStatePath;
  }
  const context = await browser.newContext(contextOptions);
  await installBrowserGuards(context);
  await context.addInitScript(buildInitObserverScript(sessionSeed), sessionSeed);
  const page = await context.newPage();

  const fullUrl = `${validateTargetUrl(baseUrl)}${routeSpec.route}`;
  const readySelectors = routeSpec.ready_selectors || ["main"];
  const skeletonSelectors = routeSpec.skeleton_selectors || [];
  const clickSelectors = routeSpec.click_selectors || ["main button:not([disabled])"];

  return {
    async probeOnce({ warmup }) {
      let errors = 0;
      const onPageError = () => {
        errors += 1;
      };
      const onConsole = (msg) => {
        if (msg.type() === "error") errors += 1;
      };
      page.on("pageerror", onPageError);
      page.on("console", onConsole);
      try {
        await page.goto(fullUrl, {
          waitUntil: "domcontentloaded",
          timeout: navigationTimeoutMs,
        });
        await page.waitForFunction(
          ({ ready, skeletons }) => {
            const hasReady = ready.some((sel) => document.querySelector(sel) !== null);
            if (!hasReady) return false;
            const hasSkeleton = skeletons.some((sel) => document.querySelector(sel) !== null);
            return !hasSkeleton;
          },
          { ready: readySelectors, skeletons: skeletonSelectors },
          { timeout: navigationTimeoutMs },
        ).catch(() => {});

        const mainContentMs = await page.evaluate(() => {
          const state = window.__scaleProbeState || {};
          if (typeof state.lcpMs === "number" && Number.isFinite(state.lcpMs) && state.lcpMs > 0) {
            return state.lcpMs;
          }
          return performance.now();
        });

        // Click first available interactive target and measure in-page response latency.
        const firstClickMs = await page.evaluate(async (selectors) => {
          const state = window.__scaleProbeState || { eventDurations: [] };
          const beforeCount = state.eventDurations.length;
          let target = null;
          for (const sel of selectors) {
            const found = document.querySelector(sel);
            if (found && typeof found.click === "function") {
              target = found;
              break;
            }
          }
          const t0 = performance.now();
          if (target) {
            target.click();
          }
          await new Promise((res) =>
            requestAnimationFrame(() => requestAnimationFrame(res)),
          );
          const rafDelta = Math.max(0, performance.now() - t0);
          if (state.eventDurations.length > beforeCount) {
            const observed = state.eventDurations[state.eventDurations.length - 1];
            if (typeof observed === "number" && Number.isFinite(observed) && observed >= 0) {
              return observed;
            }
          }
          return rafDelta;
        }, clickSelectors);

        return {
          mainContentMs: warmup ? 0 : Number(mainContentMs) || 0,
          firstClickMs: warmup ? 0 : Number(firstClickMs) || 0,
          pageErrors: warmup ? 0 : errors,
        };
      } catch {
        return {
          mainContentMs: null,
          firstClickMs: null,
          pageErrors: warmup ? 0 : errors + 1,
        };
      } finally {
        page.off("pageerror", onPageError);
        page.off("console", onConsole);
      }
    },
    async close() {
      await closeBrowserResources({ browser, context, page });
    },
  };
}

export function parseArgs(argv) {
  const out = {
    journey: "",
    baseUrl: DEFAULT_FRONTEND_URL,
    storageState: "",
    manifest: "",
    routes: "",
    out: "",
    durationSeconds: 110,
    targetIterations: null,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = argv[i + 1];
    if (arg === "--journey") {
      out.journey = next;
      i += 1;
    } else if (arg === "--base-url") {
      out.baseUrl = next;
      i += 1;
    } else if (arg === "--storage-state") {
      out.storageState = next;
      i += 1;
    } else if (arg === "--manifest") {
      out.manifest = next;
      i += 1;
    } else if (arg === "--routes") {
      out.routes = next;
      i += 1;
    } else if (arg === "--out") {
      out.out = next;
      i += 1;
    } else if (arg === "--duration-seconds") {
      out.durationSeconds = Number(next);
      i += 1;
    } else if (arg === "--target-iterations") {
      out.targetIterations = Number(next);
      i += 1;
    }
  }
  return out;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.journey || !args.out) {
    console.error("usage: probe.mjs --journey <j1..j7|smoke> --out <probes.json> [options]");
    process.exit(3);
  }
  if (!Number.isFinite(args.durationSeconds) || args.durationSeconds <= 0) {
    console.error(`invalid --duration-seconds: ${args.durationSeconds}`);
    process.exit(3);
  }
  if (
    args.targetIterations !== null &&
    (!Number.isInteger(args.targetIterations) || args.targetIterations <= 0)
  ) {
    console.error(`invalid --target-iterations: ${args.targetIterations}`);
    process.exit(3);
  }
  validateTargetUrl(args.baseUrl);
  await verifyScaleStackTarget(args.baseUrl);
  const manifest = args.manifest ? JSON.parse(readFileSync(args.manifest, "utf8")) : null;
  const routesConfig = loadRoutes(args.routes || undefined);
  const routeSpec = resolveRoute(args.journey, routesConfig, manifest);
  const sessionSeed = extractSessionSeed(manifest);

  const driver = await createPlaywrightDriver({
    baseUrl: args.baseUrl,
    routeSpec,
    storageStatePath: args.storageState || undefined,
    sessionSeed,
  });
  try {
    const result = await runProbeLoop(driver, {
      journey: args.journey,
      route: routeSpec.route,
      durationSeconds: args.durationSeconds,
      targetIterations:
        args.targetIterations ?? (args.journey === "smoke" ? 2 : 25),
    });
    writeJsonAtomic(args.out, result);
  } finally {
    await driver.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((err) => {
    console.error(`scale-probe failed: ${err?.message || err}`);
    process.exit(1);
  });
}
