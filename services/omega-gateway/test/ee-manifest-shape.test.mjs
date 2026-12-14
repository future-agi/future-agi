// The gateway must load the manifest EE actually serves. EE keeps its direct-client families
// (/os, /billing, /auth, /files) in `eeOnly` and lists browser routes under /workspace only; the
// compiler mirrors that rule, so such a manifest compiles, and none of its eeOnly paths becomes
// reachable from a browser.
//
// The fixture is synthetic (this repository holds no copy of EE's route list). To check a real
// manifest, point OMEGA_EE_ROUTE_MANIFEST_FILE at one or more console-route-manifest.v1.json
// files (joined with the platform path delimiter); the last test compiles each one the way
// manifest-source.mjs does.
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { compileConsoleRouteManifest } from "../src/manifest.mjs";
import {
  checkPolicyAgainstManifest,
  loadRoutePolicy,
} from "../src/route-policy.mjs";
import { decidePreflight, decideRoute } from "../src/routes.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE_FILE = path.join(
  here,
  "fixtures",
  "ee-shaped-route-manifest.fixture.json",
);
const POLICY_FILE = path.join(here, "..", "config", "selfhost-route-policy.json");
const EE_ONLY_FAMILIES = ["/os", "/billing", "/auth", "/files"];

const readFixture = () => JSON.parse(fs.readFileSync(FIXTURE_FILE, "utf8"));
const shippedPolicy = () => {
  const { policy, reason } = loadRoutePolicy(POLICY_FILE);
  assert.equal(reason, undefined);
  return policy;
};

/** Compile the way manifest-source.mjs does for a manifest EE served. */
function compileAsServed(raw, policy = shippedPolicy()) {
  const manifest = compileConsoleRouteManifest(raw, {
    triggerSignatureRoutes: policy.triggerSignature,
  });
  checkPolicyAgainstManifest(policy, manifest);
  return manifest;
}

/** A concrete request path for a template; every parameter gets one plain segment. */
const concrete = (template) =>
  template.replace(/\{[a-zA-Z][a-zA-Z0-9]*\}/gu, "probe-1");

function assertEeOnlyUnreachable(manifest) {
  for (const route of manifest.routes)
    assert.match(route.path, /^\/workspace(?:\/|$)/u, route.path);
  for (const entry of manifest.eeOnly) {
    const probe = concrete(entry.path);
    for (const method of ["GET", "POST", "PUT", "PATCH", "DELETE"]) {
      const decision = decideRoute(method, probe, manifest);
      assert.equal(decision.allowed, false, `${method} ${probe}`);
      assert.equal(decision.reason, "route_not_in_manifest", `${method} ${probe}`);
    }
    assert.equal(decidePreflight(probe, manifest).allowed, false, probe);
  }
}

test("an EE-shaped manifest with /os, /billing, /auth and /files in eeOnly compiles", () => {
  const raw = readFixture();
  const families = new Set(
    raw.eeOnly.map((entry) => `/${entry.path.split("/")[1]}`),
  );
  assert.deepEqual([...families].sort(), [...EE_ONLY_FAMILIES].sort());
  assert.ok(raw.eeOnly.some((entry) => entry.path === "/os/connectors"));
  assert.ok(raw.eeOnly.some((entry) => entry.path === "/os/custom-connectors"));

  const manifest = compileAsServed(raw);
  assert.equal(manifest.routes.length, raw.routes.length);
  assert.equal(manifest.eeOnly.length, raw.eeOnly.length);
  assert.ok(manifest.eeOnly.every((entry) => entry.surface === "ee-only"));
  assertEeOnlyUnreachable(manifest);

  // The browser routes still work.
  assert.equal(
    decideRoute("GET", "/workspace/x-fixture/items", manifest).allowed,
    true,
  );
  assert.equal(
    decideRoute("GET", "/workspace/x-fixture/items/a/children/b", manifest)
      .allowed,
    true,
  );
});

test("a browser route outside /workspace is refused, so /os can never be admitted", () => {
  // Move a whole family to the browser list, so the only thing that can fail the compile is
  // the browser rule itself (no entry of that family is left behind in eeOnly).
  const inFamily = (family) => (entry) =>
    entry.path === family || entry.path.startsWith(`${family}/`);
  for (const family of EE_ONLY_FAMILIES) {
    const raw = readFixture();
    const moved = raw.eeOnly.filter(inFamily(family));
    assert.ok(moved.length > 0, family);
    raw.eeOnly = raw.eeOnly.filter((entry) => !inFamily(family)(entry));
    raw.routes.push(...moved);
    assert.throws(
      () => compileAsServed(raw),
      /is in the wrong manifest list/u,
      `${family} routes as browser routes`,
    );
  }
  for (const pathname of ["/os", "/os/probe", "/osx/probe", "/workspaces/probe", "/x-fixture"]) {
    const raw = readFixture();
    raw.eeOnly = raw.eeOnly.filter((entry) => !inFamily("/os")(entry));
    raw.routes.push({
      method: "GET",
      path: pathname,
      role: "member",
      body: "none",
      timeout: "read",
      rate: "read",
    });
    assert.throws(() => compileAsServed(raw), /is in the wrong manifest list/u, pathname);
  }
});

test("an eeOnly entry under /workspace is refused", () => {
  const raw = readFixture();
  raw.eeOnly.push({
    method: "GET",
    path: "/workspace/x-fixture/ee-only",
    role: "member",
    body: "none",
    timeout: "read",
    rate: "read",
  });
  assert.throws(() => compileAsServed(raw), /is in the wrong manifest list/u);
});

const realFiles = (process.env.OMEGA_EE_ROUTE_MANIFEST_FILE ?? "")
  .split(path.delimiter)
  .filter(Boolean);

test(
  "EE's real console-route-manifest.v1.json compiles and keeps eeOnly closed",
  { skip: realFiles.length === 0 && "OMEGA_EE_ROUTE_MANIFEST_FILE is not set" },
  (t) => {
    for (const file of realFiles) {
      const raw = JSON.parse(fs.readFileSync(file, "utf8"));
      const manifest = compileAsServed(raw);
      assertEeOnlyUnreachable(manifest);
      t.diagnostic(
        JSON.stringify({
          file: path.basename(path.dirname(file)),
          routes: manifest.routes.length,
          eeOnly: manifest.eeOnly.length,
          eeOnlyOs: manifest.eeOnly.filter((entry) => entry.path.startsWith("/os/")).length,
        }),
      );
    }
  },
);
