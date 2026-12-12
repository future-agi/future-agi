// The product wall at the gateway: only a verified key that names
// the route's product reaches EE; paused products keep reads and refuse new work with 503; a route
// with no product is refused (default deny); nothing a browser can edit or replay gets past it.
import { randomBytes } from "node:crypto";
import test from "node:test";
import assert from "node:assert/strict";
import { loadConfig } from "../src/policy.mjs";
import { isAllowedRoute } from "../src/routes.mjs";
import {
  compileRouteProducts,
  decideProduct,
  productsForPath,
} from "../src/product-wall.mjs";
import {
  ALL_PRODUCTS_ACTIVE,
  EXCHANGE,
  claimsOf,
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  json,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";

const VERIFIED = { verified: true };
const LOCAL_REMOTE = "http://127.0.0.1:9";
const ROOT = "/workspace/x-fixture";
const ALPHA = `${ROOT}/alpha`;
const CRATES = `${ROOT}/crates`;
const PLATFORM = `${ROOT}/platform`;
const SHARED = `${CRATES}/shared-zone`;
const OUTSIDE_PRODUCTS = "/x-fixture-ee/unknown";
const ENCODED_CRATES = `${ROOT}/%63rates`;
const DETAIL_PATH = `${CRATES}/x1`;
const WORK_PATH = `${DETAIL_PATH}/work`;

const ROUTE_POLICY = fixturePolicy((raw) => {
  raw.products.routes.push(
    { prefix: CRATES, product: "sandboxes" },
    { prefix: SHARED, product: ["console", "sandboxes"] },
  );
  return raw;
});
const TABLE = ROUTE_POLICY.products;
const MANIFEST = fixtureManifest((raw) => {
  const routes = [
    ["GET", CRATES],
    ["POST", CRATES],
    ["GET", `${CRATES}/{id}`],
    ["POST", `${CRATES}/{id}/work`],
    ["GET", SHARED],
    ["GET", `${SHARED}/{id}`],
  ];
  for (const [method, path] of routes) {
    const write = method === "POST";
    raw.routes.push({
      method,
      path,
      role: "member",
      body: write ? "json" : "none",
      timeout: write ? "write" : "read",
      rate: write ? "write" : "read",
    });
  }
  return raw;
}, ROUTE_POLICY);

// Sample the policy's overrides, including a shared prefix nested under a single-product prefix.
const FAMILIES = [
  ["GET", ALPHA, "console"],
  ["GET", CRATES, "sandboxes"],
  ["POST", CRATES, "sandboxes"],
  ["POST", WORK_PATH, "sandboxes"],
  ["POST", `${ROOT}/bundles`, "deployments"],
  ["PUT", `${ROOT}/bundles/bundle-1`, "deployments"],
  ["GET", SHARED, "console,sandboxes"],
  ["GET", `${SHARED}/x1`, "console,sandboxes"],
  ["GET", PLATFORM, "platform"],
];

test("every route family the allow-list admits names exactly its product", () => {
  for (const [method, path, product] of FAMILIES) {
    assert.equal(productsForPath(TABLE, path)?.join(","), product, path);
    assert.equal(
      isAllowedRoute(method, path, MANIFEST),
      true,
      `${method} ${path} is admitted by the manifest`,
    );
  }
  // Every route the fixture manifest admits names a product: a manifest route this table does
  // not cover would be refused 403 no_product for every caller.
  for (const route of MANIFEST.routes) {
    const sample = route.path
      .replace("{id}", "x1")
      .replace("{workspaceId}", "33333333-3333-4333-8333-333333333333");
    assert.equal(isAllowedRoute(route.method, sample, MANIFEST), true);
    assert.notEqual(
      productsForPath(TABLE, sample),
      undefined,
      `${route.method} ${route.path} names no product`,
    );
  }
  for (const method of ["GET", "POST"]) {
    assert.equal(
      isAllowedRoute(method, "/x-fixture-ee/gamma", MANIFEST),
      false,
    );
  }

  // A segment boundary, not a string prefix: the longer policy prefix must not match here.
  assert.deepEqual(productsForPath(TABLE, `${CRATES}x`), ["console"]);
  assert.equal(productsForPath(TABLE, OUTSIDE_PRODUCTS), undefined);
  assert.equal(productsForPath(TABLE, ENCODED_CRATES), undefined);
  assert.equal(productsForPath(TABLE, `${CRATES}/%E0%A4%A`), undefined);
  assert.equal(
    productsForPath(TABLE, `${CRATES}/my%20file.txt`)?.join(),
    "sandboxes",
  );
});

test("emergency stop remains available while Console work is paused, but resume does not", () => {
  const scopes = ["workspace", "organization"];
  const stopPath = (scope) => `${ROOT}/halt/${scope}`;
  const policy = fixturePolicy((raw) => {
    raw.products.whilePaused.push(
      ...scopes.map((scope) => ({ method: "POST", path: stopPath(scope) })),
    );
    return raw;
  });
  const claims = { products: { console: "paused" }, rollout_epoch: 1 };
  assert.equal(
    productsForPath(policy.products, `${ROOT}/halt/state`)?.join(","),
    "console",
  );
  for (const scope of scopes) {
    assert.equal(
      decideProduct(policy.products, "POST", stopPath(scope), claims, VERIFIED)
        .ok,
      true,
    );
    assert.equal(
      decideProduct(
        policy.products,
        "POST",
        `${stopPath(scope)}/unhalt`,
        claims,
        VERIFIED,
      ).status,
      503,
    );
  }
});

test("the table is strict: a typo fails the load instead of widening the wall", () => {
  const good = {
    schemaVersion: "omega-route-products/v1",
    about: "",
    products: ["console"],
    routes: [{ prefix: ALPHA, product: "console" }],
    whilePaused: [],
  };
  assert.doesNotThrow(() => compileRouteProducts(good));
  const broken = [
    { ...good, extra: 1 },
    { ...good, schemaVersion: "v2" },
    { ...good, products: ["console", "platform"] },
    { ...good, routes: [{ prefix: ALPHA, product: "consle" }] },
    { ...good, routes: [{ prefix: ALPHA, product: [] }] },
    {
      ...good,
      routes: [{ prefix: ALPHA, product: ["console", "platform"] }],
    },
    { ...good, routes: [...good.routes, ...good.routes] },
    { ...good, routes: [{ prefix: `${ALPHA}/`, product: "console" }] },
    {
      ...good,
      routes: [{ prefix: ALPHA, product: "console", method: "GET" }],
    },
    { ...good, whilePaused: [{ method: "GET", path: ALPHA }] },
  ];
  for (const input of broken) assert.throws(() => compileRouteProducts(input));
});

test("the decision: unverified, absent, other product, platform, shared and paused", () => {
  const claims = (products) => ({ products });
  assert.deepEqual(
    decideProduct(TABLE, "GET", CRATES, claims(ALL_PRODUCTS_ACTIVE), {
      verified: false,
    }),
    {
      status: 503,
      error: "verification_unavailable",
      reason: "unverified_claims",
    },
  );
  assert.equal(
    decideProduct(TABLE, "GET", CRATES, {}, VERIFIED).error,
    "product_not_admitted",
  );
  assert.equal(
    decideProduct(TABLE, "GET", CRATES, claims({ sandboxes: "on" }), VERIFIED)
      .error,
    "product_not_admitted",
  );
  assert.equal(
    decideProduct(TABLE, "GET", CRATES, claims({ console: "active" }), VERIFIED)
      .status,
    404,
  );
  assert.equal(
    decideProduct(TABLE, "GET", PLATFORM, claims({ hub: "paused" }), VERIFIED)
      .ok,
    true,
  );
  assert.equal(
    decideProduct(TABLE, "GET", PLATFORM, claims({}), VERIFIED).status,
    404,
  );
  assert.equal(
    decideProduct(
      TABLE,
      "GET",
      SHARED,
      claims({ sandboxes: "active" }),
      VERIFIED,
    ).ok,
    true,
  );
  assert.deepEqual(
    decideProduct(
      TABLE,
      "GET",
      OUTSIDE_PRODUCTS,
      claims(ALL_PRODUCTS_ACTIVE),
      VERIFIED,
    ),
    { status: 403, error: "route_not_allowed", reason: "no_product" },
  );
  const paused = claims({ console: "paused" });
  assert.equal(decideProduct(TABLE, "GET", ALPHA, paused, VERIFIED).ok, true);
  assert.deepEqual(decideProduct(TABLE, "POST", ALPHA, paused, VERIFIED), {
    status: 503,
    error: "product_paused",
    reason: "console",
    retryAfterSeconds: 30,
  });
  assert.equal(
    decideProduct(TABLE, "POST", `${ROOT}/beta/x1/cancel`, paused, VERIFIED).ok,
    true,
  );
  // The deploy-supplied exemption also supports a parameter in the final segment.
  const policy = fixturePolicy((raw) => {
    raw.products.whilePaused.push({ method: "PUT", path: `${ROOT}/beta/{id}` });
    return raw;
  });
  const betaDetail = `${ROOT}/beta/x1`;
  assert.equal(
    decideProduct(TABLE, "PUT", betaDetail, paused, VERIFIED).status,
    503,
  );
  assert.equal(
    decideProduct(policy.products, "PUT", betaDetail, paused, VERIFIED).ok,
    true,
  );
  assert.equal(
    decideProduct(policy.products, "DELETE", betaDetail, paused, VERIFIED)
      .status,
    503,
  );
  // At the product wall, a shared route stays open even for new work while one product is active.
  const mixed = claims({ console: "paused", sandboxes: "active" });
  assert.equal(decideProduct(TABLE, "GET", SHARED, mixed, VERIFIED).ok, true);
  assert.equal(decideProduct(TABLE, "POST", SHARED, mixed, VERIFIED).ok, true);
});

async function gateway(t, { exchange, withJwks = true } = {}) {
  // Cloud mode requires the JWKS (and a shared limit store, injected here as memory); a gateway
  // without a JWKS can only run in local mode, on loopback.
  const config = loadConfig(
    withJwks
      ? cloudEnv(t)
      : {
          OMEGA_GATEWAY_MODE: "local",
          OMEGA_REMOTE_BASE_URL: LOCAL_REMOTE,
          OMEGA_SESSION_EXCHANGE_URL: new URL(
            new URL(EXCHANGE).pathname,
            LOCAL_REMOTE,
          ).href,
        },
  );
  const { base, calls } = await startGateway(t, {
    config,
    handler: { exchange },
    manifest: MANIFEST,
    routePolicy: ROUTE_POLICY,
  });
  const call = async (method, path, authorization, headers = {}) => {
    const response = await fetch(`${base}${path}`, {
      method,
      headers: { authorization, ...headers },
    });
    return {
      status: response.status,
      body: await response.json().catch(() => null),
      retryAfter: response.headers.get("retry-after"),
    };
  };
  return { call, calls };
}

test("refused at the gateway: B's key, an edited claim, no JWKS, HEAD, case, encoding and X-Forwarded-For", async (t) => {
  const { call, calls } = await gateway(t);
  const keyB = mintAssertion({ products: {} });
  const keyA2 = mintAssertion({ products: { console: "active" } });
  for (const [key, path] of [
    [keyB, CRATES],
    [keyB, ALPHA],
    [keyB, PLATFORM],
    [keyA2, CRATES],
    [mintAssertion({ products: undefined, rollout_epoch: undefined }), CRATES],
  ]) {
    const answer = await call("GET", path, `Bearer ${key}`, {
      "x-forwarded-for": "10.0.0.1",
    });
    assert.equal(answer.status, 404, path);
    assert.equal(answer.body.error, "product_not_admitted");
  }
  // B edits its own key to name every product: the signature no longer matches.
  const [prefixAndHeader, , signature] = keyB.split(".");
  const editedClaims = { ...claimsOf(keyB), products: ALL_PRODUCTS_ACTIVE };
  const editedBody = Buffer.from(JSON.stringify(editedClaims)).toString(
    "base64url",
  );
  const edited = `${prefixAndHeader}.${editedBody}.${signature}`;
  const forged = await call("GET", CRATES, `Bearer ${edited}`);
  assert.equal(forged.status, 401);
  assert.equal(forged.body.reason, "bad_signature");
  // A path that is not a route at all is refused before any credential is read, with the same answer
  // for every caller, so it reveals nothing about any product: 403 route_not_allowed. An encoded
  // spelling of a product family names no product (default deny).
  for (const [method, path, reason] of [
    ["GET", CRATES.replace("workspace", "WORKSPACE"), undefined],
    ["GET", `${ROOT}/Crates`, undefined],
    ["HEAD", CRATES, undefined],
    // The manifest's encoding rule refuses an encoded unreserved letter before this wall.
    ["GET", ENCODED_CRATES, "path_refused"],
    ["GET", `${ROOT}/beta/x1%2F..%2F..%2Fcrates`, undefined],
  ]) {
    const answer = await call(method, path, `Bearer ${keyB}`);
    assert.equal(answer.status, 403, `${method} ${path}`);
    if (method !== "HEAD") assert.equal(answer.body.error, "route_not_allowed");
    if (reason) assert.equal(answer.body.reason, reason);
  }
  assert.equal(calls.upstream.length, 0, "nothing reached EE");
});

test("a gateway with no JWKS trusts no claim: 503 verification_unavailable, nothing reaches EE", async (t) => {
  const { call, calls } = await gateway(t, { withJwks: false });
  const answer = await call("GET", CRATES, `Bearer ${mintAssertion()}`);
  assert.equal(answer.status, 503);
  assert.equal(answer.body.error, "verification_unavailable");
  assert.equal(calls.upstream.length, 0);
});

test("Django's rollout refusals keep their meaning through the browser-token path", async (t) => {
  for (const [status, code] of [
    [404, "product_not_admitted"],
    [503, "verification_unavailable"],
  ]) {
    const { call, calls } = await gateway(t, {
      exchange: () => json({ code }, status),
    });
    const answer = await call(
      "GET",
      CRATES,
      `Bearer ${randomBytes(32).toString("base64url")}`,
    );
    assert.equal(answer.status, status);
    assert.equal(answer.body.error, code);
    assert.equal(calls.exchange.length, 1);
    assert.equal(calls.upstream.length, 0);
  }
});

test("A is admitted; paused keeps reads and refuses new work with 503 and Retry-After", async (t) => {
  const { call, calls } = await gateway(t);
  assert.equal(
    (await call("GET", CRATES, `Bearer ${mintAssertion()}`)).status,
    200,
  );
  const paused = mintAssertion({
    products: { ...ALL_PRODUCTS_ACTIVE, sandboxes: "paused" },
  });
  assert.equal(
    (await call("GET", DETAIL_PATH, `Bearer ${paused}`)).status,
    200,
  );
  const refused = await call(
    "POST",
    WORK_PATH,
    `Bearer ${mintAssertion({ products: { sandboxes: "paused" } })}`,
  );
  assert.equal(refused.status, 503);
  assert.equal(refused.body.error, "product_paused");
  assert.equal(refused.retryAfter, "30");
  // Other products are unaffected by the pause.
  assert.equal((await call("POST", ALPHA, `Bearer ${paused}`)).status, 200);
  assert.deepEqual(
    calls.upstream.map(
      ({ url, init }) => `${init.method} ${new URL(url).pathname}`,
    ),
    [`GET ${CRATES}`, `GET ${DETAIL_PATH}`, `POST ${ALPHA}`],
  );
});
