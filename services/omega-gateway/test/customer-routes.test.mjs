import test from "node:test";
import assert from "node:assert/strict";
import {
  isAllowedPath,
  isAllowedRoute,
  isBundleRoute,
} from "../src/policy.mjs";
import { fixtureManifest } from "./helpers.mjs";

const METHODS = [
  "GET",
  "HEAD",
  "POST",
  "PUT",
  "PATCH",
  "DELETE",
  "OPTIONS",
  "TRACE",
];
const BROWSER_ROOT = "/workspace/x-fixture";
const BETA = `${BROWSER_ROOT}/beta`;
const CRATES = `${BROWSER_ROOT}/x-crates`;
const KIOSKS = `${BROWSER_ROOT}/x-kiosks`;
const TALLY = `${BROWSER_ROOT}/x-tally`;
const FOLIOS = `${BROWSER_ROOT}/x-folios`;
const BUNDLES = `${BROWSER_ROOT}/bundles`;
const EE_ONLY_ROOT = "/x-fixture-ee";
const EE_ONLY = `${EE_ONLY_ROOT}/gamma`;
const EE_ONLY_DETAIL = `${EE_ONLY}/{id}/x-deep/{kioskId}/x-journal`;
const CRATE_ID = "crate-0123456789abcdef";

// Extend the shared fixture with the shapes these tests exercise: multiple parameters,
// a nested path parameter, and action suffixes that allow only specific methods.
const manifest = fixtureManifest((raw) => {
  Object.assign(raw.params, {
    crateId: "crate-[0-9a-f]{16}",
    edition: "[1-9][0-9]*",
    leafPath: "[a-z0-9.%_-]+(?:/[a-z0-9.%_-]+)*",
    kioskId: "[a-z0-9][a-z0-9_-]*",
  });
  for (const [method, path, body = method === "GET" ? "none" : "json"] of [
    ["GET", BETA],
    ["POST", BETA],
    ["PUT", `${BETA}/settings`],
    ["PATCH", `${BETA}/{id}`],
    ["POST", `${BETA}/{id}/x-flip`],
    ["POST", `${BETA}/{id}/x-flip/{id}/x-undo`],
    ["GET", `${BETA}/{id}/x-leaves`],
    ["GET", `${BETA}/{id}/x-leaves/{leafPath}`],
    ["PUT", `${BETA}/{id}/x-leaves/{leafPath}`, "bundle"],
    ["GET", `${BETA}/{id}/x-stamps`],
    ["POST", `${BETA}/{id}/x-stamps`],
    ["POST", `${BETA}/{id}/x-stamps/{id}/x-reapply`],
    ["GET", `${BETA}/{id}/x-trail`],
    ["POST", `${BETA}/{id}/x-fold`],
    ["POST", `${BETA}/{id}/x-unfold`],
    ["GET", CRATES],
    ["POST", CRATES],
    ["GET", `${CRATES}/{crateId}`],
    ["DELETE", `${CRATES}/{crateId}`],
    ["GET", `${CRATES}/{crateId}/x-glance`],
    ["GET", `${CRATES}/{crateId}/x-journal`],
    ["POST", `${CRATES}/{crateId}/x-stamp`],
    ["POST", `${CRATES}/{crateId}/x-editions/{edition}/x-revert`],
    ["GET", KIOSKS],
    ["POST", `${KIOSKS}/x-cards/{id}/x-attach`],
    ["POST", `${KIOSKS}/x-handoff/x-finish`],
    ["POST", `${KIOSKS}/x-custom-card`],
    ["GET", `${KIOSKS}/x-links/{kioskId}`],
    ["DELETE", `${KIOSKS}/x-links/{kioskId}`],
    ["POST", `${KIOSKS}/x-links/{kioskId}/x-marks`],
    ["PUT", `${KIOSKS}/x-links/{kioskId}/x-slots/{kioskId}`],
    ["DELETE", `${KIOSKS}/x-links/{kioskId}/x-slots/{kioskId}`],
    ["PUT", `${KIOSKS}/x-book`],
    ["GET", TALLY],
    ["GET", BUNDLES],
    ["POST", `${FOLIOS}/x-items`],
    ["GET", `${FOLIOS}/{kioskId}/x-send`],
    ["POST", `${FOLIOS}/x-receive/x-inspect`],
    ["POST", `${FOLIOS}/x-receive`, "bundle"],
  ]) {
    const rate = method === "GET" ? "read" : "write";
    raw.routes.push({
      method,
      path,
      role: "member",
      body,
      timeout: rate,
      rate,
    });
  }
  raw.eeOnly.push({
    method: "GET",
    path: EE_ONLY_DETAIL,
    role: "member",
    body: "none",
    timeout: "read",
    rate: "read",
  });
  return raw;
});

function assertRoutes(allowed, cases) {
  for (const [method, path] of cases) {
    assert.equal(
      isAllowedRoute(method, path, manifest),
      allowed,
      `${method} ${path}`,
    );
  }
}

function assertClosed(paths) {
  assertRoutes(
    false,
    paths.flatMap((path) => METHODS.map((method) => [method, path])),
  );
}

test("admits only declared shapes in a collection with nested items", () => {
  const item = `${BETA}/item-1`;
  assertRoutes(true, [
    ["GET", BETA],
    ["POST", BETA],
    ["GET", `${BETA}/settings`],
    ["PUT", `${BETA}/settings`],
    ["GET", item],
    ["PATCH", item],
    ["DELETE", item],
    ["POST", `${item}/x-flip`],
    ["POST", `${item}/x-flip/flip-1/x-undo`],
    ["GET", `${item}/x-leaves`],
    ["GET", `${item}/x-leaves/sub/leaf.dat`],
    ["PUT", `${item}/x-leaves/sub/my%20leaf.dat`],
    ["GET", `${item}/x-stamps`],
    ["POST", `${item}/x-stamps`],
    ["POST", `${item}/x-stamps/stamp-1/x-reapply`],
    ["GET", `${item}/x-trail`],
    ["POST", `${item}/x-fold`],
    ["POST", `${item}/x-unfold`],
  ]);
  assertRoutes(false, [
    ["GET", `${item}/x-other`],
    ["POST", `${BETA}/settings`],
    ["PUT", `${item}/x-leaves/sub%2Fleaf.dat`],
  ]);
});

test("matches strict item and edition parameters on declared methods", () => {
  const item = `${CRATES}/${CRATE_ID}`;
  assertRoutes(true, [
    ["GET", CRATES],
    ["POST", CRATES],
    ["GET", item],
    ["DELETE", item],
    ["GET", `${item}/x-glance`],
    ["GET", `${item}/x-journal`],
    ["POST", `${item}/x-stamp`],
    ["POST", `${item}/x-editions/3/x-revert`],
  ]);
  assertRoutes(false, [
    ["GET", `${CRATES}/crate-1`],
    ["PATCH", `${item}/x-flags`],
    ["POST", `${item}/x-editions`],
    ["POST", `${item}/x-editions/0/x-revert`],
  ]);
});

test("prefix families never admit HEAD, OPTIONS, TRACE or traversal", () => {
  const item = `${CRATES}/${CRATE_ID}`;
  for (const method of ["HEAD", "OPTIONS", "TRACE", "CONNECT"]) {
    assertRoutes(false, [
      [method, BETA],
      [method, item],
    ]);
  }
  assertClosed([
    `${BETA}/`,
    `${BETA}//x-flip`,
    `${BETA}/item-1/x-leaves/../../../x-fixture-ee/gamma`,
    `${BETA}/item-1/x-leaves/%2e%2e%2f%2e%2e%2fx-fixture-ee%2fgamma`,
    `${BETA}/item-1/x-leaves/%2E%2E/x-other`,
    `${BETA}/./item-1`,
    `${CRATES}/%2e/${CRATE_ID}`,
    `${item}/%2F/x-journal`,
    `${BETA}/item-1%5Cother`,
    `${BETA}/item-1%00`,
    `${BETA}x`,
    `${BETA}-extra`,
    `${CRATES}.json`,
  ]);
});

test("declared EE-only routes stay closed for every method", () => {
  assert.ok(
    manifest.eeOnly.some(
      ({ method, path }) => method === "GET" && path === EE_ONLY,
    ),
  );
  assert.ok(
    manifest.eeOnly.some(
      ({ method, path }) => method === "POST" && path === EE_ONLY,
    ),
  );
  assert.ok(
    manifest.eeOnly.some(
      ({ method, path }) => method === "GET" && path === EE_ONLY_DETAIL,
    ),
  );
  const detail = `${EE_ONLY}/item-1/x-deep/item-2/x-journal`;
  assertClosed([
    EE_ONLY,
    `${EE_ONLY}/item-1`,
    `${EE_ONLY}/item-1/x-flip`,
    detail,
    `/workspace/x-fixture/../../x-fixture-ee/gamma`,
    `${BETA}/../../../x-fixture-ee/gamma`,
    "/%78-fixture-ee/gamma",
  ]);
  assert.equal(isAllowedPath(EE_ONLY, manifest), false);
  assert.equal(isAllowedPath(detail, manifest), false);
});

test("EE-only namespace projections and alternate spellings stay closed", () => {
  const browserPath = `${KIOSKS}/x-links/link_1`;
  assertRoutes(true, [["GET", browserPath]]);
  const suffix = browserPath.slice(BROWSER_ROOT.length);
  assertClosed([
    `${EE_ONLY_ROOT}${suffix}`,
    `${EE_ONLY}${suffix}`,
    `${EE_ONLY}/x-kiosks`,
    `${EE_ONLY}/x-kiosks/x-cards`,
    `${EE_ONLY}/x-kiosks/item-1`,
    `${EE_ONLY}/x-kiosks/item-1/x-handoff/x-begin`,
    `${EE_ONLY}/x-custom-card`,
    `${EE_ONLY}/x-custom-card/item-1/x-attach`,
    `${EE_ONLY}/x-links/x-map`,
    `${EE_ONLY}/x-links/x-trail/item-1/x-history`,
    `${EE_ONLY}/x-gates`,
    `${EE_ONLY}/x-gates/x-journal`,
    "/x-fixture-ee",
    "/X-FIXTURE-EE/gamma",
    `/${EE_ONLY}`,
    "/x-fixture-ee/%67amma/x-links/x-map",
  ]);
});

test("bundle-sized bodies are allowed only on matching bundle routes", () => {
  assertRoutes(true, [
    ["GET", BUNDLES],
    ["POST", `${FOLIOS}/x-items`],
  ]);
  for (const [allowed, method, path] of [
    [true, "POST", BUNDLES],
    [true, "PUT", `${BETA}/item-1/x-leaves/sub/leaf.dat`],
    [true, "POST", `${FOLIOS}/x-receive`],
    [false, "GET", BUNDLES],
    [false, "POST", BETA],
    [false, "POST", `${BETA}/item-1/x-flip`],
    [false, "PUT", `${BETA}/item-1/x-leaves`],
    [false, "POST", `${FOLIOS}/x-items`],
  ]) {
    assert.equal(
      isBundleRoute(method, path, manifest),
      allowed,
      `${method} ${path}`,
    );
  }
});

test("admits literal and parameterized routes by exact shape and method", () => {
  const link = `${KIOSKS}/x-links/link_1`;
  const slot = `${link}/x-slots/slot_1`;
  const send = `${FOLIOS}/folio_1/x-send`;
  const receive = `${FOLIOS}/x-receive`;
  assertRoutes(true, [
    ["GET", KIOSKS],
    ["POST", `${KIOSKS}/x-cards/card-1/x-attach`],
    ["POST", `${KIOSKS}/x-handoff/x-finish`],
    ["POST", `${KIOSKS}/x-custom-card`],
    ["GET", link],
    ["DELETE", link],
    ["POST", `${link}/x-marks`],
    ["PUT", slot],
    ["DELETE", slot],
    ["PUT", `${KIOSKS}/x-book`],
    ["GET", TALLY],
    ["GET", send],
    ["POST", `${receive}/x-inspect`],
    ["POST", receive],
  ]);
  assertRoutes(false, [
    ["POST", KIOSKS],
    ["DELETE", KIOSKS],
    ["GET", `${KIOSKS}/x-cards/card-1/x-attach`],
    ["GET", `${KIOSKS}/x-handoff/x-finish`],
    ["PATCH", link],
    ["GET", slot],
    ["POST", slot],
    ["GET", `${KIOSKS}/x-handoff/x-return`],
    ["GET", `${link}/x-proof`],
    ["GET", `${KIOSKS}/x-book`],
    ["POST", `${KIOSKS}/x-book`],
    ["DELETE", `${KIOSKS}/x-book`],
    ["PUT", `${KIOSKS}/x-book/x-marks`],
    ["POST", `${EE_ONLY}/x-pings/x-one`],
    ["POST", `${EE_ONLY}/x-pings/x-two`],
    ["GET", `${KIOSKS}/x-links/../../x-fixture-ee/gamma`],
    ["POST", TALLY],
    ["DELETE", receive],
    ["GET", `${receive}/x-inspect`],
    ["POST", send],
    ["GET", `${EE_ONLY}/x-kiosks/kiosk-1/x-handoff`],
    ["POST", `${EE_ONLY}/x-custom-card`],
  ]);
});
