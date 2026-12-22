// Record-only Playwright hold-phase browser probe for scale runs.
// Runs 1 sequential headless Chromium context (trace/video off) on core 7,
// measures in-page main-content and first-click timing, and writes scale-probes/1 JSON.
import { randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { isIP } from "node:net";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const PROBES_SCHEMA = "scale-probes/1";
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
const SAFE_SUFFIXES = [".local", ".internal", ".invalid", ".localhost"];
const BLOCKED_SINGLE_LABELS = new Set(["prod", "production", "staging", "dev"]);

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

function isSafeIPv6(ip) {
  const lower = ip.toLowerCase();
  if (lower === "::1" || lower === "0:0:0:0:0:0:0:1") return true;
  if (lower.startsWith("fc") || lower.startsWith("fd")) return true;
  if (/^fe[89ab]/.test(lower)) return true;
  return false;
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
  if (cleaned === "localhost") return true;
  if (!cleaned.includes(".")) {
    return SINGLE_LABEL_RE.test(cleaned) && !BLOCKED_SINGLE_LABELS.has(cleaned);
  }
  if (!SAFE_SUFFIXES.some((suffix) => cleaned.endsWith(suffix))) return false;
  return cleaned.split(".").every((label) => DNS_LABEL_RE.test(label));
}

export function validateTargetUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    throw new Error("target URL must be a non-empty http(s) URL");
  }
  let parsed;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    throw new Error(`invalid target URL: ${rawUrl}`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`target URL must be http or https: ${rawUrl}`);
  }
  if (parsed.username || parsed.password) {
    throw new Error("target URL must not contain embedded credentials");
  }
  if (!isSafeTargetHost(parsed.hostname)) {
    throw new Error(`refusing unsafe target host ${parsed.hostname}`);
  }
  return rawUrl.trim().replace(/\/+$/, "");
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

  if (warmup) {
    await driver.probeOnce({ warmup: true });
  }

  const startedAt = clock();
  const deadline = startedAt + Math.max(1, Number(durationSeconds));
  const mainContentMs = [];
  const firstClickMs = [];
  let pageErrors = 0;

  while (mainContentMs.length < targetIterations && clock() < deadline) {
    const sample = await driver.probeOnce({ warmup: false });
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
  };
  if (storageStatePath) {
    contextOptions.storageState = storageStatePath;
  }
  const context = await browser.newContext(contextOptions);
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
      } finally {
        page.off("pageerror", onPageError);
        page.off("console", onConsole);
      }
    },
    async close() {
      await context.close();
      await browser.close();
    },
  };
}

export function parseArgs(argv) {
  const out = {
    journey: "",
    baseUrl: "http://frontend:3000",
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
  validateTargetUrl(args.baseUrl);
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
