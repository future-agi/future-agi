// A hidden feature answers with EE's 404 envelope after credentials and product
// admission, regardless of role. Removing its hidden entry restores the role floor.
import fs from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import { loadConfig } from "../src/policy.mjs";
import { createRateLimiter } from "../src/ratelimit.mjs";
import { decideIdentity, decideRoute } from "../src/routes.mjs";
import {
  cloudEnv,
  FIXTURE_MANIFEST_FILE,
  fixtureManifest,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";
import { visibleFamilyManifest } from "./visible-families.mjs";

const HIDDEN_FEATURE = "x-fixture-hidden";
const HIDDEN_PREFIX = "/workspace/x-fixture/hidden";
const SIGNATURE_PREFIX = "/workspace/x-fixture/hooks";
const BETA_PREFIX = "/workspace/x-fixture/beta";
const fixtureWithHiddenRoutes = (edit = (raw) => raw) =>
  fixtureManifest((raw) => {
    raw.hidden[HIDDEN_FEATURE].paths.push(SIGNATURE_PREFIX);
    // Exercise each supported method and both exact and descendant prefixes.
    for (const [method, suffix, role] of [
      ["GET", "", "admin"],
      ["POST", "", "admin"],
      ["GET", "/{id}", "member"],
      ["PUT", "/{id}", "admin"],
      ["PATCH", "/{id}", "admin"],
      ["DELETE", "/{id}", "owner"],
      ["POST", "/{id}/revise", "member"],
    ]) {
      const kind = method === "GET" ? "read" : "write";
      raw.routes.push({
        method,
        path: `${HIDDEN_PREFIX}${suffix}`,
        role,
        body: method === "GET" || method === "DELETE" ? "none" : "json",
        timeout: kind,
        rate: kind,
      });
    }
    return edit(raw);
  });
const FIXTURE = fixtureWithHiddenRoutes();
const HIDDEN = FIXTURE.routes.filter((route) => route.hiddenBy !== undefined);
const VISIBLE_WRITES = fixtureManifest((raw) => {
  delete raw.hidden[HIDDEN_FEATURE];
  raw.params.entryId = raw.params.id;
  const metadata = {
    role: "member",
    body: "json",
    timeout: "write",
    rate: "write",
  };
  raw.routes.push(
    {
      ...metadata,
      method: "POST",
      path: `${BETA_PREFIX}/{id}/entries/{entryId}/restore`,
    },
    { ...metadata, method: "PATCH", path: `${BETA_PREFIX}/{id}` },
  );
  return raw;
});
const TENANT_B = {
  sub: "44444444-4444-4444-8444-444444444444",
  org_id: "55555555-5555-4555-8555-555555555555",
  workspace_id: "66666666-6666-4666-8666-666666666666",
};
const NOT_OFFERED_KEYS = [
  "schemaVersion",
  "error",
  "code",
  "message",
  "request_id",
];

async function gateway(t, manifest = FIXTURE, { capacity = 10_000 } = {}) {
  const refusals = [];
  const classes = Object.fromEntries(
    ["read", "write"].map((name) => [
      name,
      [{ scope: "user", capacity, perSecond: 0.001 }],
    ]),
  );
  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    rateLimiter: createRateLimiter({ classes }),
    refusalLog: (line) => refusals.push(line),
  });
  const call = async (method, path, claims = {}, { token } = {}) => {
    const body = method === "GET" || method === "DELETE" ? undefined : "{}";
    const response = await fetch(`${base}${path}`, {
      method,
      body,
      headers: {
        ...(token === null
          ? {}
          : { authorization: `Bearer ${token ?? mintAssertion(claims)}` }),
        ...(body === undefined
          ? {}
          : { "content-type": "application/json", "idempotency-key": "k-1" }),
      },
    });
    return {
      status: response.status,
      body: await response.json(),
      requestId: response.headers.get("x-request-id"),
    };
  };
  return { call, upstream: calls.upstream, refusals };
}

const forwarded = (upstream) =>
  upstream.map(({ url, init }) => `${init.method} ${new URL(url).pathname}`);

test("the fixture's hidden entry marks exactly the routes under its prefix", () => {
  assert.deepEqual(
    FIXTURE.hidden.map(({ id }) => id),
    [HIDDEN_FEATURE],
  );
  assert.equal(HIDDEN.length, 9);
  assert.equal(
    HIDDEN.filter((route) => route.credential === "trigger-signature").length,
    1,
  );
  for (const route of FIXTURE.routes) {
    const underHiddenPrefix = [HIDDEN_PREFIX, SIGNATURE_PREFIX].some(
      (prefix) => route.path === prefix || route.path.startsWith(`${prefix}/`),
    );
    assert.equal(
      route.hiddenBy,
      underHiddenPrefix ? HIDDEN_FEATURE : undefined,
      `${route.method} ${route.path}`,
    );
  }
  const bytes = fs.readFileSync(FIXTURE_MANIFEST_FILE);
  const shown = visibleFamilyManifest(HIDDEN_FEATURE);
  assert.deepEqual(shown.hidden, []);
  assert.ok(shown.routes.every((route) => route.hiddenBy === undefined));
  assert.deepEqual(fs.readFileSync(FIXTURE_MANIFEST_FILE), bytes);
  assert.throws(
    () => visibleFamilyManifest("x-fixture-hiddden"),
    /Unknown hidden family/,
  );
});

test("a visible family has no hidden prefix and its member routes are admitted", () => {
  assert.equal(
    FIXTURE.hidden.some((feature) =>
      feature.paths.some(
        (prefix) =>
          prefix === BETA_PREFIX || prefix.startsWith(`${BETA_PREFIX}/`),
      ),
    ),
    false,
  );
  const memberRoutes = FIXTURE.routes.filter(
    (route) =>
      route.path.startsWith(`${BETA_PREFIX}/`) && route.role === "member",
  );
  assert.deepEqual(
    memberRoutes.map((route) => `${route.method} ${route.path} ${route.role}`),
    [
      `GET ${BETA_PREFIX}/{id} member`,
      `POST ${BETA_PREFIX}/{id}/cancel member`,
      `GET ${BETA_PREFIX}/settings member`,
    ],
  );
  for (const route of memberRoutes) {
    const where = `${route.method} ${route.path}`;
    const decision = decideRoute(
      route.method,
      route.path.replace("{id}", "x-1"),
      FIXTURE,
    );
    assert.equal(decision.allowed, true, where);
    assert.equal(decision.route.hiddenBy, undefined, where);
  }
});

test("a member's visible read and write requests reach EE and come back with EE's answer", async (t) => {
  const { call, upstream, refusals } = await gateway(t, VISIBLE_WRITES);
  const requests = [
    ["GET", "/workspace/x-fixture/alpha"],
    ["POST", "/workspace/x-fixture/alpha"],
    ["POST", `${BETA_PREFIX}/x-1/cancel`],
    ["POST", `${BETA_PREFIX}/x-1/entries/entry-2/restore`],
  ];
  for (const [method, path] of requests) {
    const answer = await call(method, path, { role: "member" });
    assert.equal(answer.status, 200, `${method} ${path}`);
    assert.deepEqual(answer.body, { ok: true }, `${method} ${path}`);
  }
  assert.deepEqual(
    forwarded(upstream),
    requests.map((request) => request.join(" ")),
  );
  assert.equal(refusals.length, 0);
});

test("a hidden route skips the role floor and a shown feature's admin route keeps it", () => {
  const claims = { role: "member", org_id: "o", workspace_id: "w" };
  assert.deepEqual(
    decideIdentity(decideRoute("POST", HIDDEN_PREFIX, FIXTURE), claims),
    { allowed: true },
  );
  assert.deepEqual(
    decideIdentity(decideRoute("PUT", `${BETA_PREFIX}/x-1`, FIXTURE), claims),
    { allowed: false, reason: "role_below_floor" },
  );
  assert.deepEqual(
    decideIdentity(
      decideRoute("DELETE", `${BETA_PREFIX}/x-1`, FIXTURE),
      claims,
    ),
    { allowed: false, reason: "role_below_floor" },
  );
});

test("every hidden route is 404 not_found in EE's envelope for an owner, a member and tenant B, and nothing reaches EE", async (t) => {
  const { call, upstream, refusals } = await gateway(t);
  for (const route of HIDDEN) {
    for (const [who, claims] of [
      ["owner A", { role: "owner" }],
      ["member A", { role: "member" }],
      ["owner B", { ...TENANT_B, role: "owner" }],
    ]) {
      const answer = await call(
        route.method,
        route.path.replace("{id}", "x-1"),
        claims,
      );
      const where = `${who} ${route.method} ${route.path}`;
      assert.equal(answer.status, 404, where);
      assert.deepEqual(Object.keys(answer.body), NOT_OFFERED_KEYS, where);
      assert.ok(answer.requestId, where);
      assert.deepEqual(
        answer.body,
        {
          schemaVersion: "omega-workspace/v1",
          error: { code: "not_found", message: "Not found." },
          code: "not_found",
          message: "Not found.",
          request_id: answer.requestId,
        },
        where,
      );
    }
  }
  assert.equal(upstream.length, 0, "no hidden request was forwarded");
  assert.equal(refusals.length, HIDDEN.length * 3);
  assert.ok(
    refusals.every(
      (line) =>
        line.status === 404 &&
        line.error === "not_found" &&
        line.reason === "feature_hidden",
    ),
  );
});

test("a hidden route is rate limited like any route of its class (a 404 still spends the caller's token)", async (t) => {
  const { call, upstream } = await gateway(t, FIXTURE, { capacity: 1 });
  assert.equal((await call("POST", HIDDEN_PREFIX)).status, 404);
  const over = await call("POST", HIDDEN_PREFIX);
  assert.equal(over.status, 429);
  assert.equal(over.body.error, "omega_rate_limited");
  assert.equal(upstream.length, 0);
});

test("the refusals before it are unchanged: no key is 401, a dark product is 404 product_not_admitted, an unlisted method is 403", async (t) => {
  const { call, upstream } = await gateway(t);
  assert.equal(
    (await call("GET", HIDDEN_PREFIX, {}, { token: null })).status,
    401,
  );
  const dark = await call("GET", HIDDEN_PREFIX, {
    products: { sandboxes: "active" },
  });
  assert.equal(dark.status, 404);
  assert.equal(dark.body.error, "product_not_admitted");
  for (const [method, path] of [
    ["PUT", "/workspace/x-fixture/alpha"],
    ["GET", `${BETA_PREFIX}/x-1/unlisted`],
    ["DELETE", `${HIDDEN_PREFIX}/x-1/revise`],
  ]) {
    const answer = await call(method, path);
    assert.equal(answer.status, 403, `${method} ${path}`);
    assert.equal(answer.body.error, "route_not_allowed");
  }
  const paths = [
    "/workspace/x-fixture/platform",
    `${BETA_PREFIX}/x-1`,
    "/workspace/x-fixture/alpha",
    `${BETA_PREFIX}/settings`,
  ];
  for (const [index, path] of paths.entries()) {
    const claims =
      index % 2 === 0 ? { role: "member" } : { ...TENANT_B, role: "member" };
    assert.equal((await call("GET", path, claims)).status, 200, path);
  }
  assert.deepEqual(
    forwarded(upstream),
    paths.map((path) => `GET ${path}`),
  );
});

test("deleting a feature's hidden entry brings its routes back at their role floor (the other state of the one switch)", async (t) => {
  const reopened = fixtureWithHiddenRoutes((raw) => {
    delete raw.hidden[HIDDEN_FEATURE];
    return raw;
  });
  assert.equal(
    reopened.routes.some((route) => route.hiddenBy !== undefined),
    false,
  );
  const { call, upstream } = await gateway(t, reopened);
  assert.equal(
    (await call("GET", HIDDEN_PREFIX, { role: "admin" })).status,
    200,
  );
  const member = await call("POST", HIDDEN_PREFIX, { role: "member" });
  assert.equal(member.status, 403);
  assert.equal(member.body.error, "omega_role_not_permitted");

  const listed = fixtureWithHiddenRoutes((raw) => {
    raw.hidden["x-fixture-beta"] = {
      until: "a test reason",
      paths: [BETA_PREFIX],
    };
    return raw;
  });
  assert.equal(
    listed.routes.filter((route) => route.hiddenBy === "x-fixture-beta").length,
    5,
  );
  const listedGateway = await gateway(t, listed);
  const admin = { role: "admin" };
  assert.equal(
    (await listedGateway.call("PUT", `${BETA_PREFIX}/x-1`, admin)).status,
    404,
  );
  assert.equal(listedGateway.upstream.length, 0);
  assert.equal((await call("PUT", `${BETA_PREFIX}/x-1`, admin)).status, 200);
  const memberWrite = await call("PUT", `${BETA_PREFIX}/x-1`, {
    role: "member",
  });
  assert.equal(memberWrite.status, 403);
  assert.equal(memberWrite.body.error, "omega_role_not_permitted");
  assert.deepEqual(forwarded(upstream), [
    `GET ${HIDDEN_PREFIX}`,
    `PUT ${BETA_PREFIX}/x-1`,
  ]);
});

test("visible routes reach EE at their respective member and admin floors", async (t) => {
  assert.deepEqual(VISIBLE_WRITES.hidden, []);
  const { call, upstream } = await gateway(t, VISIBLE_WRITES);
  const requests = [
    ["GET", "/workspace/x-fixture/alpha"],
    ["POST", "/workspace/x-fixture/alpha"],
    ["GET", `${BETA_PREFIX}/x-1`],
    ["POST", `${BETA_PREFIX}/x-1/cancel`],
    ["PATCH", `${BETA_PREFIX}/x-1`],
  ];
  for (const [method, path] of requests) {
    const answer = await call(method, path, { role: "member" });
    assert.equal(answer.status, 200, `${method} ${path}`);
    assert.deepEqual(answer.body, { ok: true }, `${method} ${path}`);
  }
  const owner = await call("PUT", `${BETA_PREFIX}/x-1`, { role: "owner" });
  assert.equal(owner.status, 200);
  assert.deepEqual(owner.body, { ok: true });
  const member = await call("PUT", `${BETA_PREFIX}/x-1`, { role: "member" });
  assert.equal(member.status, 403);
  assert.deepEqual(forwarded(upstream), [
    ...requests.map((request) => request.join(" ")),
    `PUT ${BETA_PREFIX}/x-1`,
  ]);
});

test("a typo in hidden fails the compile instead of hiding nothing or too much", () => {
  const entry = (path) => ({ until: "x", paths: [path] });
  const withHidden = (hidden) => () =>
    fixtureManifest((raw) => ({ ...raw, hidden }));
  assert.throws(
    () => fixtureManifest(({ hidden: _drop, ...rest }) => rest),
    /missing or unknown fields/,
  );
  assert.throws(
    withHidden({ a: { ...entry(HIDDEN_PREFIX), extra: 1 } }),
    /unknown fields/,
  );
  assert.throws(
    withHidden({ a: { ...entry(HIDDEN_PREFIX), until: " " } }),
    /needs an until/,
  );
  assert.throws(withHidden({ a: { until: "x", paths: [] } }), /needs paths/);
  assert.throws(
    withHidden({ a: entry(`${HIDDEN_PREFIX}n`) }),
    /covers no browser route/,
  );
  assert.throws(
    withHidden({ a: entry(`${BETA_PREFIX}/{id}`) }),
    /invalid path/,
  );
  assert.throws(
    withHidden({ a: entry("/x-fixture-ee/gamma") }),
    /invalid path/,
  );
  assert.throws(
    withHidden({ a: entry(HIDDEN_PREFIX), b: entry(HIDDEN_PREFIX) }),
    /listed twice/,
  );
  assert.throws(
    withHidden({
      outer: entry(HIDDEN_PREFIX),
      inner: entry(`${HIDDEN_PREFIX}/items`),
    }),
    /hidden by two features/,
  );
  assert.throws(
    withHidden({ Bad: entry(HIDDEN_PREFIX) }),
    /Invalid hidden feature/,
  );
});
