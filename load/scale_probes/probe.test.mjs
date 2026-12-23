import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  DEFAULT_FRONTEND_URL,
  PROBES_SCHEMA,
  buildProbesResult,
  buildStorageState,
  isAllowedBrowserUrl,
  loadRoutes,
  parseArgs,
  percentile,
  resolveRoute,
  runProbeLoop,
  validateTargetUrl,
  verifyScaleStackTarget,
  writeJsonAtomic,
} from "./probe.mjs";

test("target safety guard allows internal/local hosts and blocks public/dev/prod hosts", () => {
  for (const ok of [
    "http://frontend:8080",
    "http://localhost:3100",
    "http://127.0.0.1:3100",
    "http://[::1]:3100",
    "http://[fd12:3456::1]:3000",
    "http://10.0.0.5:3000",
    "http://172.16.0.4:3000",
    "http://192.168.1.9:3000",
    "https://app.scale.local",
    "https://platform.e2e.invalid",
  ]) {
    assert.ok(validateTargetUrl(ok));
  }

  for (const bad of [
    "https://app.futureagi.com",
    "https://dev.futureagi.com",
    "https://api.openai.com",
    "http://1.1.1.1",
    "http://169.254.169.254",
    "http://metadata.google.internal",
    "http://sub.google.internal:3000",
    "http://metadata:3000",
    "http://instance-data:3000",
    "http://[fd00:ec2::254]:80",
    "http://[fe80::1]:3000",
    "http://[fc::1]:3000",
    "http://[fd::1]:3000",
    "http://[::ffff:169.254.169.254]:80",
    "http://2852039166:80",
    "http://0xa9fea9fe:80",
    "http://@localhost:3000",
    "http://localhost:3000?q=1",
    "http://localhost:3000#frag",
    "http://0.0.0.0:3000",
    "http://prod:3000",
    "http://dev:3000",
    "ftp://localhost:21",
    "",
  ]) {
    assert.throws(() => validateTargetUrl(bad), { message: /.+/ }, bad);
  }
});

test("resolveRoute resolves every journey route and substitutes j7 environment id", () => {
  const routes = loadRoutes();
  for (const journey of ["j1", "j2", "j3", "j4", "j5", "j6", "smoke"]) {
    const resolved = resolveRoute(journey, routes);
    assert.ok(resolved.route.startsWith("/dashboard"), journey);
  }
  const j7Fallback = resolveRoute("j7", routes, { orgs: [{}] });
  assert.equal(j7Fallback.route, "/dashboard/simulate/rl-training");

  const j7Detail = resolveRoute("j7", routes, {
    orgs: [{ harness_environment_id: "env-42" }],
  });
  assert.equal(j7Detail.route, "/dashboard/simulate/environments/env-42");
});

test("percentile computes deterministic linear-interpolated p95", () => {
  assert.equal(percentile([], 95), 0);
  assert.equal(percentile([123.4567], 95), 123.457);
  const values = Array.from({ length: 20 }, (_, i) => (i + 1) * 10);
  assert.equal(percentile(values, 95), 190.5);
});

test("buildStorageState produces Playwright localStorage payload", () => {
  const state = buildStorageState("http://frontend:8080/", {
    access_token: "acc-demo",
    refresh_token: "ref-demo",
  });
  assert.equal(state.origins[0].origin, "http://frontend:8080");
  const entries = Object.fromEntries(
    state.origins[0].localStorage.map((item) => [item.name, item.value]),
  );
  assert.equal(entries.accessToken, "acc-demo");
  assert.equal(entries.refreshToken, "ref-demo");
  assert.equal(entries.rememberMe, "true");
});

test("runProbeLoop skips warmup, honors hold deadline, and emits valid scale-probes/1 JSON", async () => {
  let now = 1000;
  let calls = 0;
  const driver = {
    async probeOnce({ warmup }) {
      calls += 1;
      if (warmup) {
        return { mainContentMs: 9999, firstClickMs: 9999, pageErrors: 5 };
      }
      now += 4; // 4s per iteration -> 25 iterations = 100s <= 110s hold window
      return {
        mainContentMs: 200 + calls * 5,
        firstClickMs: 20 + calls * 2,
        pageErrors: calls === 3 ? 1 : 0,
      };
    },
  };

  const result = await runProbeLoop(driver, {
    journey: "j1",
    route: "/dashboard/simulate/environments",
    durationSeconds: 110,
    targetIterations: 25,
    clock: () => now,
  });

  assert.equal(result.schema, PROBES_SCHEMA);
  assert.equal(result.journey, "j1");
  assert.equal(result.route, "/dashboard/simulate/environments");
  assert.equal(result.probe_count, 25);
  assert.equal(result.page_errors, 1);
  assert.ok(result.main_content_p95_ms > 200 && result.main_content_p95_ms < 500);
  assert.ok(result.first_click_p95_ms > 20 && result.first_click_p95_ms < 100);

  // Stop strictly before spilling past the hold deadline.
  let slowNow = 2000;
  const slowDriver = {
    async probeOnce({ warmup }) {
      if (!warmup) slowNow += 30;
      return { mainContentMs: 300, firstClickMs: 40, pageErrors: 0 };
    },
  };
  const bounded = await runProbeLoop(slowDriver, {
    journey: "j5",
    route: "/dashboard",
    durationSeconds: 100,
    targetIterations: 25,
    clock: () => slowNow,
  });
  assert.equal(bounded.probe_count, 4);

  const dir = mkdtempSync(join(tmpdir(), "scale-probe-test-"));
  try {
    const outFile = join(dir, "probes.json");
    writeJsonAtomic(outFile, buildProbesResult({
      journey: "j1",
      route: "/dashboard/simulate/environments",
      mainContentMs: [100, 200, 300],
      firstClickMs: [10, 20, 30],
      pageErrors: 0,
    }));
    const disk = JSON.parse(readFileSync(outFile, "utf8"));
    assert.equal(disk.schema, "scale-probes/1");
    assert.equal(disk.probe_count, 3);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("runProbeLoop counts warmup inside deadline, survives probe errors, and rejects invalid numeric options", async () => {
  // Slow warmup consumes almost entire window, preventing spillover past deadline.
  let now = 5000;
  let measuredCalls = 0;
  const slowWarmupDriver = {
    async probeOnce({ warmup }) {
      if (warmup) {
        now += 95;
        throw new Error("warmup navigation timeout");
      }
      measuredCalls += 1;
      now += 10;
      return { mainContentMs: 250, firstClickMs: 30, pageErrors: 0 };
    },
  };
  const warmupBounded = await runProbeLoop(slowWarmupDriver, {
    journey: "j1",
    route: "/dashboard/simulate/environments",
    durationSeconds: 100,
    targetIterations: 25,
    clock: () => now,
  });
  assert.equal(measuredCalls, 1);
  assert.equal(warmupBounded.probe_count, 1);
  assert.equal(warmupBounded.page_errors, 0);

  // Mid-loop thrown error and null-timed error sample both increment page_errors without aborting.
  let errNow = 6000;
  let step = 0;
  const flakyDriver = {
    async probeOnce({ warmup }) {
      if (warmup) return { mainContentMs: 0, firstClickMs: 0, pageErrors: 0 };
      step += 1;
      errNow += 5;
      if (step === 1) {
        throw new Error("navigation timeout");
      }
      if (step === 2) {
        return { mainContentMs: null, firstClickMs: null, pageErrors: 1 };
      }
      return { mainContentMs: 120, firstClickMs: 15, pageErrors: 0 };
    },
  };
  const flakyResult = await runProbeLoop(flakyDriver, {
    journey: "smoke",
    route: "/dashboard/simulate/environments",
    durationSeconds: 60,
    targetIterations: 2,
    clock: () => errNow,
  });
  assert.equal(flakyResult.probe_count, 2);
  assert.equal(flakyResult.page_errors, 2);

  await assert.rejects(() =>
    runProbeLoop(flakyDriver, {
      journey: "j1",
      route: "/dashboard",
      durationSeconds: Number.NaN,
      targetIterations: 5,
    }),
  );
  await assert.rejects(() =>
    runProbeLoop(flakyDriver, {
      journey: "j1",
      route: "/dashboard",
      durationSeconds: 30,
      targetIterations: 0,
    }),
  );

  // CLI rejects NaN/non-positive numeric flags with exit code 3.
  const probeScript = join(dirname(fileURLToPath(import.meta.url)), "probe.mjs");
  for (const badArgs of [
    ["--journey", "j1", "--out", "/tmp/x.json", "--duration-seconds", "NaN"],
    ["--journey", "j1", "--out", "/tmp/x.json", "--duration-seconds", "0"],
    ["--journey", "j1", "--out", "/tmp/x.json", "--target-iterations", "0"],
    ["--journey", "j1", "--out", "/tmp/x.json", "--target-iterations", "1.5"],
  ]) {
    const res = spawnSync(process.execPath, [probeScript, ...badArgs], {
      encoding: "utf8",
    });
    assert.equal(res.status, 3, `expected exit 3 for ${badArgs.join(" ")}`);
  }
});

test("default frontend URL matches frontend/docker-entrypoint.sh internal port", () => {
  const repoRoot = dirname(dirname(dirname(fileURLToPath(import.meta.url))));
  const entrypoint = readFileSync(
    join(repoRoot, "frontend", "docker-entrypoint.sh"),
    "utf8",
  );
  const match = entrypoint.match(/FRONTEND_HTTP_PORT:-(\d+)/);
  assert.ok(match, "expected FRONTEND_HTTP_PORT default in frontend/docker-entrypoint.sh");
  const expectedUrl = `http://frontend:${match[1]}`;
  assert.equal(DEFAULT_FRONTEND_URL, expectedUrl);
  assert.equal(parseArgs([]).baseUrl, expectedUrl);
});

test("verifyScaleStackTarget validates frontend /config.js VITE_HOST_API and backend /e2e/scale-marker/", async () => {
  const okFetch = async (url) => {
    if (url === "http://frontend:8080/config.js") {
      return {
        ok: true,
        status: 200,
        async text() {
          return 'window.__ENV__ = { VITE_HOST_API: "http://backend" };';
        },
      };
    }
    if (url === "http://backend/e2e/scale-marker/") {
      return {
        ok: true,
        status: 200,
        async json() {
          return { scale_stack: true };
        },
      };
    }
    return { ok: false, status: 404, async text() { return ""; } };
  };
  const verified = await verifyScaleStackTarget("http://frontend:8080", {
    fetchImpl: okFetch,
  });
  assert.deepEqual(verified, {
    frontendUrl: "http://frontend:8080",
    backendUrl: "http://backend",
  });

  // Missing scale marker (404) must fail closed.
  await assert.rejects(
    () =>
      verifyScaleStackTarget("http://frontend:8080", {
        fetchImpl: async (url) =>
          url.endsWith("/config.js")
            ? {
                ok: true,
                status: 200,
                async text() {
                  return 'window.__ENV__ = { VITE_HOST_API: "http://backend" };';
                },
              }
            : { ok: false, status: 404, async json() { return {}; } },
      }),
    /scale marker check failed/,
  );

  // Public VITE_HOST_API must be refused before fetching marker.
  await assert.rejects(
    () =>
      verifyScaleStackTarget("http://frontend:8080", {
        fetchImpl: async () => ({
          ok: true,
          status: 200,
          async text() {
            return 'window.__ENV__ = { VITE_HOST_API: "https://app.futureagi.com" };';
          },
        }),
      }),
    /refusing unsafe target host/,
  );
});

test("browser guard covers http, https, ws, wss, redirects, and blocks service workers", async () => {
  for (const ok of [
    "http://frontend:8080/dashboard",
    "http://backend/accounts/workspace/list/",
    "ws://frontend:8080/ws",
    "wss://backend/ws",
    "about:blank",
    "data:text/plain,ok",
    "blob:http://frontend:8080/abc",
  ]) {
    assert.equal(isAllowedBrowserUrl(ok), true, ok);
  }
  for (const bad of [
    "https://app.futureagi.com/api",
    "wss://app.futureagi.com/ws",
    "ws://169.254.169.254/latest",
    "http://1.1.1.1/",
    "file:///etc/passwd",
    "",
  ]) {
    assert.equal(isAllowedBrowserUrl(bad), false, bad);
  }

  const { installBrowserGuards } = await import("./probe.mjs");
  const routeHandlers = [];
  const wsHandlers = [];
  const fakeContext = {
    async route(pattern, handler) {
      routeHandlers.push({ pattern, handler });
    },
    async routeWebSocket(pattern, handler) {
      wsHandlers.push({ pattern, handler });
    },
  };
  await installBrowserGuards(fakeContext);
  assert.equal(routeHandlers.length, 1);
  assert.equal(wsHandlers.length, 1);

  const runHttpRoute = async (url, hops, { method = "GET" } = {}) => {
    const responses = Array.isArray(hops) ? hops : [hops];
    const actions = [];
    let idx = 0;
    let disposedCount = 0;
    let lastResp = null;
    await routeHandlers[0].handler({
      request: () => ({ url: () => url, method: () => method }),
      async fetch(opts) {
        actions.push(["fetch", opts]);
        const spec = responses[Math.min(idx++, responses.length - 1)];
        if (spec.throwErr) {
          throw new Error(spec.throwErr);
        }
        const fakeResp = {
          status: () => spec.status ?? 200,
          headers: () => (spec.location ? { location: spec.location } : {}),
          async dispose() {
            disposedCount += 1;
          },
        };
        lastResp = fakeResp;
        return fakeResp;
      },
      async fulfill(opts) {
        actions.push(["fulfill", opts.response === lastResp]);
      },
      async continue() {
        actions.push(["continue"]);
      },
      async abort(reason) {
        actions.push(["abort", reason]);
      },
    });
    return { actions, disposedCount };
  };

  // Safe HTTP URL -> fetched with maxRedirects:0 and fulfilled.
  assert.deepEqual(
    (await runHttpRoute("http://frontend:8080/dashboard", { status: 200 })).actions,
    [
      ["fetch", { maxRedirects: 0 }],
      ["fulfill", true],
    ],
  );
  // Unsafe direct URL -> aborted before fetch.
  assert.deepEqual(
    (await runHttpRoute("https://app.futureagi.com/api", { status: 200 })).actions,
    [["abort", "blockedbyclient"]],
  );
  // Safe URL 302-redirecting to external host -> disposed and aborted before following.
  const singleBad = await runHttpRoute("http://frontend:8080/go", {
    status: 302,
    location: "https://app.futureagi.com/login",
  });
  assert.deepEqual(singleBad.actions, [
    ["fetch", { maxRedirects: 0 }],
    ["abort", "blockedbyclient"],
  ]);
  assert.equal(singleBad.disposedCount, 1);

  // 2-hop redirect chain local -> local -> external -> intermediate disposed and aborted.
  const multiHopBad = await runHttpRoute("http://frontend:8080/hop1", [
    { status: 302, location: "/hop2" },
    { status: 302, location: "https://app.futureagi.com/leak" },
  ]);
  assert.deepEqual(multiHopBad.actions, [
    ["fetch", { maxRedirects: 0 }],
    ["fetch", { url: "http://frontend:8080/hop2", method: "GET", maxRedirects: 0 }],
    ["abort", "blockedbyclient"],
  ]);
  assert.equal(multiHopBad.disposedCount, 2);

  // 2-hop safe redirect local -> local -> 200 -> intermediate disposed, final 200 fulfilled.
  const multiHopOk = await runHttpRoute("http://frontend:8080/hop1", [
    { status: 302, location: "/dashboard" },
    { status: 200 },
  ]);
  assert.deepEqual(multiHopOk.actions, [
    ["fetch", { maxRedirects: 0 }],
    ["fetch", { url: "http://frontend:8080/dashboard", method: "GET", maxRedirects: 0 }],
    ["fulfill", true],
  ]);
  assert.equal(multiHopOk.disposedCount, 1);

  // Redirect loop exceeding hop limit -> disposed and aborted.
  const hopOverflow = await runHttpRoute(
    "http://frontend:8080/loop",
    Array.from({ length: 8 }, (_, i) => ({ status: 302, location: `/loop?n=${i}` })),
  );
  assert.equal(hopOverflow.actions.at(-1)[0], "abort");
  assert.equal(hopOverflow.actions.at(-1)[1], "blockedbyclient");

  // Closed-context / navigation-cancel rejections in fetch, abort, fulfill, and ws.close resolve cleanly.
  await assert.doesNotReject(async () => {
    await routeHandlers[0].handler({
      request: () => ({ url: () => "http://frontend:8080/in-flight", method: () => "GET" }),
      async fetch() {
        throw new Error("Request context disposed");
      },
      async abort() {
        throw new Error("Target page, context or browser has been closed");
      },
      async fulfill() {
        throw new Error("Target closed");
      },
      async continue() {
        throw new Error("Target closed");
      },
    });
  });

  // Pre-connect WebSocket guard: safe connects, unsafe closes (even if close rejects) without closing page.
  const safeWsEvents = [];
  wsHandlers[0].handler({
    url: () => "ws://frontend:8080/ws",
    connectToServer: () => safeWsEvents.push("connect"),
    close: () => safeWsEvents.push("close"),
  });
  assert.deepEqual(safeWsEvents, ["connect"]);

  const badWsEvents = [];
  wsHandlers[0].handler({
    url: () => "wss://app.futureagi.com/ws",
    connectToServer: () => badWsEvents.push("connect"),
    close: () => {
      badWsEvents.push("close");
      return Promise.reject(new Error("Target closed"));
    },
  });
  assert.deepEqual(badWsEvents, ["close"]);
});
