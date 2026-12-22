import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import {
  PROBES_SCHEMA,
  buildProbesResult,
  buildStorageState,
  loadRoutes,
  percentile,
  resolveRoute,
  runProbeLoop,
  validateTargetUrl,
  writeJsonAtomic,
} from "./probe.mjs";

test("target safety guard allows internal/local hosts and blocks public/dev/prod hosts", () => {
  for (const ok of [
    "http://frontend:3000",
    "http://localhost:3100",
    "http://127.0.0.1:3100",
    "http://[::1]:3100",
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
  const state = buildStorageState("http://frontend:3000/", {
    access_token: "acc-demo",
    refresh_token: "ref-demo",
  });
  assert.equal(state.origins[0].origin, "http://frontend:3000");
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
