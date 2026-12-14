// EE serves its /os planes (/os/connectors, /os/channels, /os/memory, ...) to
// direct host clients and lists them in its manifest's `eeOnly`. Its own
// compiler takes browser routes under /workspace only. The gateway's compiler
// mirrors that rule, so EE's real manifest compiles here: before, an `eeOnly`
// /os entry was refused as "in the wrong manifest list" and the gateway never
// loaded EE's manifest at all. An /os entry still never reaches EE through the
// gateway, and an /os browser route is refused at compile time, as EE refuses it.
import test from "node:test";
import assert from "node:assert/strict";
import { compileConsoleRouteManifest } from "../src/manifest.mjs";
import { decideRoute } from "../src/routes.mjs";
import { fixtureManifestSource, fixturePolicy } from "./helpers.mjs";

const { triggerSignature } = fixturePolicy();
const compile = (source) =>
  compileConsoleRouteManifest(source, {
    triggerSignatureRoutes: triggerSignature,
  });

// The fixture with EE-shaped /os entries in eeOnly, on a fresh copy.
function withOsPlanes() {
  const source = fixtureManifestSource();
  const like = source.eeOnly[0];
  source.eeOnly = [
    ...source.eeOnly,
    { ...like, method: "GET", path: "/os/connectors" },
    { ...like, method: "GET", path: "/os/channels" },
    { ...like, method: "GET", path: "/os/memory" },
  ];
  return source;
}

test("EE's /os planes listed in eeOnly compile", () => {
  const compiled = compile(withOsPlanes());
  for (const path of ["/os/connectors", "/os/channels", "/os/memory"])
    assert.ok(
      compiled.eeOnly.some((entry) => entry.path === path),
      `${path} is kept as an eeOnly entry`,
    );
  assert.equal(
    compiled.routes.some((entry) => entry.path.startsWith("/os")),
    false,
  );
});

test("an /os eeOnly entry is never admitted from the browser", () => {
  const compiled = compile(withOsPlanes());
  for (const path of ["/os/connectors", "/os/channels", "/os/memory"]) {
    const decision = decideRoute("GET", path, compiled);
    assert.equal(decision.allowed, false, path);
    assert.equal(decision.reason, "route_not_in_manifest", path);
  }
});

test("an /os path in the browser routes is refused, as EE refuses it", () => {
  const source = fixtureManifestSource();
  source.routes = [
    ...source.routes,
    { ...source.routes[0], path: "/os/connectors" },
  ];
  assert.throws(() => compile(source), /wrong manifest list/);
});

test("a /workspace path in eeOnly is still refused", () => {
  const source = fixtureManifestSource();
  source.eeOnly = [{ ...source.eeOnly[0], path: "/workspace/x-fixture/alpha" }];
  assert.throws(() => compile(source), /wrong manifest list/);
});
