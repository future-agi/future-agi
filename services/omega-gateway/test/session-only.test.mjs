// Session-only policy rejects verified API-key claims before rate limiting and body reads.
// Unlisted operations remain available to keys, and session assertions can reach EE.
import { randomBytes } from "node:crypto";
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { loadConfig } from "../src/policy.mjs";
import { createRateLimiter } from "../src/ratelimit.mjs";
import {
  checkSessionOnlyRoutes,
  decideSessionOnly,
} from "../src/session-only.mjs";
import {
  claimsOf,
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  json,
  mintAssertion,
  mintKeyAssertion,
  startGateway,
} from "./helpers.mjs";

const configFor = (t) => loadConfig(cloudEnv(t));
const KEY = {
  "x-api-key": "fixture-key",
  "x-secret-key": randomBytes(32).toString("hex"),
};
const browser = () => `Bearer ${randomBytes(32).toString("hex")}`;
const BROWSER = browser();
const MEMBER = browser();
const PERSON_ONLY = "/workspace/x-fixture/person-only";
const DECISION = `${PERSON_ONLY}/item-1`;
const SETTINGS = `${PERSON_ONLY}/settings`;
const SETTINGS_DOC = JSON.stringify({ options: { enabled: false } });
const ADMIN_SETTING = `${PERSON_ONLY}/admin-option`;
const ADMIN_DOC = JSON.stringify({ enabled: true });
const CHANNEL_MINT = "POST /workspace/x-fixture/rooms/{id}/door/channel";
const REFUSED = {
  error: "omega_human_session_required",
  reason: "session_only_verb",
};

const routeId = ({ method, path }) => `${method} ${path}`;

function fixtureRoute(
  method,
  path,
  {
    role = "member",
    body = ["GET", "DELETE"].includes(method) ? "none" : "json",
  } = {},
) {
  const rate = method === "GET" ? "read" : "write";
  return { method, path, role, body, timeout: rate, rate };
}

function withSessionRoutes({ open = [], restricted = [], existing = [] } = {}) {
  const routePolicy = fixturePolicy((raw) => ({
    ...raw,
    sessionOnly: [...raw.sessionOnly, ...restricted.map(routeId), ...existing],
  }));
  const manifest = fixtureManifest(
    (raw) => ({ ...raw, routes: [...raw.routes, ...open, ...restricted] }),
    routePolicy,
  );
  return { manifest, routePolicy };
}

// Only the synthetic fixture has a family whose writes are human-only by naming convention.
const fixturePersonOnlyWrites = (routes) =>
  routes
    .filter(
      ({ method, path }) =>
        method !== "GET" &&
        (path === PERSON_ONLY || path.startsWith(`${PERSON_ONLY}/`)),
    )
    .map(routeId);

// Check contract operations by shape: parameter names need not match between the two inputs.
const shape = (id) => id.replace(/\{[^}]+\}/g, "{}");
const unheld = (operations, manifest, sessionOnly) => {
  const routed = new Map(
    manifest.routes.map(routeId).map((id) => [shape(id), id]),
  );
  const listed = new Set([...sessionOnly].map(shape));
  return operations
    .filter((id) => routed.has(shape(id)) && !listed.has(shape(id)))
    .map((id) => routed.get(shape(id)));
};

test("the table lists exactly the manifest's session-only verbs, and a write route that looks like one cannot be added unlisted", () => {
  const {
    manifest,
    routePolicy: { sessionOnly },
  } = withSessionRoutes({
    existing: [CHANNEL_MINT],
  });
  assert.deepEqual(
    [...sessionOnly],
    [`POST ${PERSON_ONLY}/{id}`, `PUT ${SETTINGS}`, CHANNEL_MINT],
  );
  assert.deepEqual(
    [...fixturePersonOnlyWrites(manifest.routes), CHANNEL_MINT].sort(),
    [...sessionOnly].sort(),
  );
  assert.deepEqual(
    manifest.routes
      .filter((route) => route.credential === "channel-mint")
      .map(routeId),
    [CHANNEL_MINT],
  );
  // The fixture guard catches new writes in the family, not reads or adjacent families.
  assert.deepEqual(
    fixturePersonOnlyWrites([
      { method: "POST", path: PERSON_ONLY },
      { method: "PUT", path: `${PERSON_ONLY}/nested/{id}` },
      { method: "POST", path: `${PERSON_ONLY}/{id}/review` },
      { method: "PATCH", path: `${PERSON_ONLY}/{id}` },
      { method: "GET", path: `${PERSON_ONLY}/{id}/review` },
      { method: "GET", path: SETTINGS },
      { method: "POST", path: `${PERSON_ONLY}-report` },
      { method: "POST", path: "/workspace/x-fixture/alpha" },
    ]),
    [
      `POST ${PERSON_ONLY}`,
      `PUT ${PERSON_ONLY}/nested/{id}`,
      `POST ${PERSON_ONLY}/{id}/review`,
      `PATCH ${PERSON_ONLY}/{id}`,
    ],
  );
  assert.throws(
    () => checkSessionOnlyRoutes(manifest, [`POST ${PERSON_ONLY}/{id}/absent`]),
    /names no manifest route/,
  );
  assert.doesNotThrow(() => checkSessionOnlyRoutes(manifest, sessionOnly));
});

test("the decision fails closed: only auth_method session passes a listed route; unlisted routes are not judged", () => {
  const sandboxes = "/workspace/x-fixture/sandboxes";
  const ordinaryWrite = `${sandboxes}/item-1/step`;
  const {
    manifest,
    routePolicy: { sessionOnly },
  } = withSessionRoutes({
    open: [
      fixtureRoute("GET", PERSON_ONLY),
      fixtureRoute("GET", SETTINGS),
      fixtureRoute("GET", ADMIN_SETTING, { role: "admin" }),
      fixtureRoute("POST", `${sandboxes}/{id}/step`),
    ],
  });
  const route = (method, path) => manifest.match(method, path).route;
  const decision = route("POST", DECISION);
  assert.equal(
    decideSessionOnly(decision, { auth_method: "session" }, sessionOnly),
    null,
  );
  for (const claims of [
    { auth_method: "api_key" },
    { auth_method: "Session" },
    { auth_method: undefined },
    {},
    null,
  ]) {
    assert.deepEqual(
      decideSessionOnly(decision, claims, sessionOnly),
      { status: 403, ...REFUSED },
      JSON.stringify(claims),
    );
  }
  for (const [method, path] of [
    ["GET", PERSON_ONLY],
    ["GET", SETTINGS],
    ["GET", ADMIN_SETTING],
    ["POST", sandboxes],
    ["POST", ordinaryWrite],
  ]) {
    assert.equal(
      decideSessionOnly(
        route(method, path),
        { auth_method: "api_key" },
        sessionOnly,
      ),
      null,
      `${method} ${path}`,
    );
  }
});

test("through the server: an API key gets 403 on both verbs and EE sees nothing; a browser session is forwarded", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    ...withSessionRoutes({
      open: [fixtureRoute("GET", PERSON_ONLY), fixtureRoute("GET", SETTINGS)],
    }),
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion()
            : mintAssertion(),
        }),
    },
  });
  const send = (method, path, headers) =>
    fetch(`${base}${path}`, {
      method,
      headers: { "content-type": "application/json", ...headers },
      body:
        method === "GET"
          ? undefined
          : path === SETTINGS
            ? SETTINGS_DOC
            : JSON.stringify({ decision: "approve" }),
    });
  for (const [method, path] of [
    ["POST", DECISION],
    ["PUT", SETTINGS],
  ]) {
    const byKey = await send(method, path, KEY);
    assert.equal(byKey.status, 403, `${method} ${path}`);
    assert.deepEqual(
      { ...(await byKey.json()), requestId: undefined },
      { ...REFUSED, requestId: undefined },
    );
  }
  assert.equal(calls.upstream.length, 0, "no key request reached EE");
  assert.equal(
    calls.exchange.length,
    2,
    "each key request was exchanged, then refused on its verified claims",
  );

  // Reads in the same family, including the same path with a different method, stay open.
  for (const path of [PERSON_ONLY, SETTINGS])
    assert.equal((await send("GET", path, KEY)).status, 200, path);
  assert.equal(calls.upstream.length, 2);
  for (const call of calls.upstream)
    assert.equal(
      claimsOf(call.init.headers.authorization.slice("Bearer ".length))
        .auth_method,
      "api_key",
    );

  // The same verbs by a browser session reach EE with a session assertion.
  for (const [method, path] of [
    ["POST", DECISION],
    ["PUT", SETTINGS],
  ]) {
    assert.equal(
      (await send(method, path, { authorization: BROWSER })).status,
      200,
      `${method} ${path}`,
    );
  }
  assert.equal(calls.upstream.length, 4);
  for (const call of calls.upstream.slice(2)) {
    const claims = claimsOf(
      call.init.headers.authorization.slice("Bearer ".length),
    );
    assert.equal(claims.auth_method, "session");
    assert.equal(call.init.headers["x-api-key"], undefined);
  }
});

test("a parameterized resource: an API key gets 403 on two writes and EE sees nothing; the key can still read and a session's writes are forwarded", async (t) => {
  const family = "/workspace/x-fixture/folios";
  const LIST = `${family}/folio-1/pages`;
  const DISCARD = `${LIST}/page-1/discard`;
  const LOCK = `${family}/folio-1/lock`;
  const LOCK_DOC = JSON.stringify({ locked: true });
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    ...withSessionRoutes({
      open: [fixtureRoute("GET", `${family}/{id}/pages`)],
      restricted: [
        fixtureRoute("POST", `${family}/{id}/pages/{id}/discard`, {
          body: "none",
        }),
        fixtureRoute("POST", `${family}/{id}/lock`),
      ],
    }),
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion()
            : mintAssertion(),
        }),
    },
  });
  const send = (method, path, headers) =>
    fetch(`${base}${path}`, {
      method,
      headers:
        path === LOCK
          ? { "content-type": "application/json", ...headers }
          : headers,
      body: path === LOCK ? LOCK_DOC : undefined,
    });
  for (const path of [DISCARD, LOCK]) {
    const byKey = await send("POST", path, KEY);
    assert.equal(byKey.status, 403, path);
    assert.deepEqual(
      { ...(await byKey.json()), requestId: undefined },
      { ...REFUSED, requestId: undefined },
      path,
    );
    // A presented assertion that says api_key is refused the same way.
    const byKeyAssertion = await send("POST", path, {
      authorization: `Bearer ${mintKeyAssertion()}`,
    });
    assert.equal(byKeyAssertion.status, 403, path);
    assert.equal((await byKeyAssertion.json()).error, REFUSED.error, path);
  }
  assert.equal(calls.upstream.length, 0, "no key write reached EE");
  assert.equal(
    calls.exchange.length,
    2,
    "each key request was exchanged, then refused on its verified claims",
  );

  // A key still reads the collection.
  assert.equal((await send("GET", LIST, KEY)).status, 200);
  assert.equal(calls.upstream.length, 1);
  assert.equal(
    claimsOf(
      calls.upstream[0].init.headers.authorization.slice("Bearer ".length),
    ).auth_method,
    "api_key",
  );

  // The same two writes by a signed-in person reach EE with a session assertion.
  for (const path of [DISCARD, LOCK]) {
    assert.equal(
      (await send("POST", path, { authorization: BROWSER })).status,
      200,
      path,
    );
  }
  assert.deepEqual(
    calls.upstream.map(
      (call) => `${call.init.method} ${new URL(call.url).pathname}`,
    ),
    [`GET ${LIST}`, `POST ${DISCARD}`, `POST ${LOCK}`],
  );
  for (const call of calls.upstream.slice(1)) {
    assert.equal(
      claimsOf(call.init.headers.authorization.slice("Bearer ".length))
        .auth_method,
      "session",
    );
    assert.equal(call.init.headers["x-api-key"], undefined);
  }
});

test("a collection: an admin's API key gets 403 on create, delete and an action, and EE sees nothing; the key can still list and the admin's session is forwarded", async (t) => {
  const collection = "/workspace/x-fixture/tiles";
  const admin = { role: "admin" };
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    ...withSessionRoutes({
      open: [fixtureRoute("GET", collection, admin)],
      restricted: [
        fixtureRoute("POST", collection, admin),
        fixtureRoute("DELETE", `${collection}/{id}`, admin),
        fixtureRoute("POST", `${collection}/{id}/flip`, admin),
      ],
    }),
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion({ role: "admin" })
            : mintAssertion({ role: "admin" }),
        }),
    },
  });
  const writes = [
    ["POST", collection, JSON.stringify({ name: "fixture-tile" })],
    ["DELETE", `${collection}/tile-1`, undefined],
    ["POST", `${collection}/tile-1/flip`, JSON.stringify({})],
  ];
  const send = (method, path, body, headers) =>
    fetch(`${base}${path}`, {
      method,
      body,
      headers:
        body === undefined
          ? headers
          : { "content-type": "application/json", ...headers },
    });
  for (const [method, path, body] of writes) {
    const byKey = await send(method, path, body, KEY);
    assert.equal(byKey.status, 403, `${method} ${path}`);
    assert.deepEqual(
      { ...(await byKey.json()), requestId: undefined },
      { ...REFUSED, requestId: undefined },
      `${method} ${path}`,
    );
    // A presented assertion that says api_key is refused the same way.
    const byKeyAssertion = await send(method, path, body, {
      authorization: `Bearer ${mintKeyAssertion({ role: "admin" })}`,
    });
    assert.equal(byKeyAssertion.status, 403, `${method} ${path}`);
    assert.equal(
      (await byKeyAssertion.json()).error,
      REFUSED.error,
      `${method} ${path}`,
    );
  }
  assert.equal(calls.upstream.length, 0, "no key write reached EE");
  assert.equal(
    calls.exchange.length,
    3,
    "each key request was exchanged, then refused on its verified claims",
  );

  // A key still lists the collection.
  assert.equal((await send("GET", collection, undefined, KEY)).status, 200);
  assert.equal(calls.upstream.length, 1);
  assert.equal(
    claimsOf(
      calls.upstream[0].init.headers.authorization.slice("Bearer ".length),
    ).auth_method,
    "api_key",
  );

  // The same three writes by a signed-in admin reach EE with a session assertion.
  for (const [method, path, body] of writes) {
    assert.equal(
      (
        await send(method, path, body, {
          authorization: BROWSER,
        })
      ).status,
      200,
      `${method} ${path}`,
    );
  }
  assert.deepEqual(
    calls.upstream.map(
      (call) => `${call.init.method} ${new URL(call.url).pathname}`,
    ),
    [
      `GET ${collection}`,
      ...writes.map(([method, path]) => `${method} ${path}`),
    ],
  );
  for (const call of calls.upstream.slice(1)) {
    assert.equal(
      claimsOf(call.init.headers.authorization.slice("Bearer ".length))
        .auth_method,
      "session",
    );
    assert.equal(call.init.headers["x-api-key"], undefined);
  }
});

test("a mixed-policy resource: an admin's API key gets 403 on each of the 6 session-only writes and EE sees nothing; the key can still list, read and create; the admin's session is forwarded", async (t) => {
  const family = "/workspace/x-fixture/gadgets";
  const gadget = `${family}/gadget-1`;
  const template = `${family}/{id}`;
  const admin = { role: "admin" };
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    ...withSessionRoutes({
      open: [
        fixtureRoute("GET", family),
        fixtureRoute("GET", template),
        fixtureRoute("POST", family, admin),
      ],
      restricted: [
        fixtureRoute("POST", `${template}/tiles`, admin),
        fixtureRoute("POST", `${template}/tiles/{id}/flip`, admin),
        fixtureRoute("POST", `${template}/labels`, admin),
        fixtureRoute("DELETE", `${template}/labels/{id}`, admin),
        fixtureRoute("POST", `${template}/unlock`, admin),
        fixtureRoute("PUT", `${template}/indicator`, admin),
      ],
    }),
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion({ role: "admin" })
            : mintAssertion({ role: "admin" }),
        }),
    },
  });
  const writes = [
    ["POST", `${gadget}/tiles`, JSON.stringify({ name: "fixture-tile" })],
    ["POST", `${gadget}/tiles/tile-1/flip`, JSON.stringify({})],
    ["POST", `${gadget}/labels`, JSON.stringify({ reason: "x" })],
    ["DELETE", `${gadget}/labels/label-1`, undefined],
    ["POST", `${gadget}/unlock`, JSON.stringify({})],
    ["PUT", `${gadget}/indicator`, JSON.stringify({ enabled: true })],
  ];
  const send = (method, path, body, headers) =>
    fetch(`${base}${path}`, {
      method,
      body,
      headers:
        body === undefined
          ? headers
          : { "content-type": "application/json", ...headers },
    });
  for (const [method, path, body] of writes) {
    const byKey = await send(method, path, body, KEY);
    assert.equal(byKey.status, 403, `${method} ${path}`);
    assert.equal(
      (await byKey.json()).error,
      REFUSED.error,
      `${method} ${path}`,
    );
    const byKeyAssertion = await send(method, path, body, {
      authorization: `Bearer ${mintKeyAssertion({ role: "admin" })}`,
    });
    assert.equal(byKeyAssertion.status, 403, `${method} ${path}`);
    assert.equal(
      (await byKeyAssertion.json()).error,
      REFUSED.error,
      `${method} ${path}`,
    );
  }
  assert.equal(calls.upstream.length, 0, "no key write reached EE");

  // The same key can still list, read and create resources in the family.
  const open = [
    ["GET", family, undefined],
    ["GET", gadget, undefined],
    ["POST", family, JSON.stringify({ name: "fixture-gadget" })],
  ];
  for (const [method, path, body] of open) {
    assert.equal(
      (await send(method, path, body, KEY)).status,
      200,
      `${method} ${path}`,
    );
  }
  assert.equal(calls.upstream.length, open.length);

  // The same six writes by a signed-in admin reach EE with a session assertion.
  for (const [method, path, body] of writes) {
    assert.equal(
      (await send(method, path, body, { authorization: BROWSER })).status,
      200,
      `${method} ${path}`,
    );
  }
  for (const call of calls.upstream.slice(open.length)) {
    assert.equal(
      claimsOf(call.init.headers.authorization.slice("Bearer ".length))
        .auth_method,
      "session",
    );
  }
  assert.equal(calls.upstream.length, open.length + writes.length);
});

test("every synthetic contract operation marked for a signed-in person that the gateway routes is session-only", () => {
  const manifest = fixtureManifest();
  const { sessionOnly } = fixturePolicy();
  const unrouted = `POST ${PERSON_ONLY}/{recordId}/absent`;
  const operations = [
    `POST ${PERSON_ONLY}/{recordId}`,
    `PUT ${SETTINGS}`,
    unrouted,
  ];
  assert.equal(new Set(operations).size, operations.length);
  const listed = new Set([...sessionOnly].map(shape));
  assert.deepEqual(
    operations.filter((id) => !listed.has(shape(id))),
    [unrouted],
  );
  assert.deepEqual(unheld(operations, manifest, sessionOnly), []);
  // A marked and admitted operation is reported if policy does not hold it to a session.
  assert.deepEqual(
    unheld(
      [`PUT ${SETTINGS}`, "GET /workspace/x-fixture/beta/{recordId}"],
      manifest,
      sessionOnly,
    ),
    ["GET /workspace/x-fixture/beta/{id}"],
  );
});

test("a session-only write with an admin floor: an admin's key gets 403 and EE sees nothing; its session is forwarded; a member is below the floor", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    ...withSessionRoutes({
      open: [fixtureRoute("GET", ADMIN_SETTING, { role: "admin" })],
      restricted: [fixtureRoute("PUT", ADMIN_SETTING, { role: "admin" })],
    }),
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion({ role: "admin" })
            : init.headers.authorization === MEMBER
              ? mintAssertion()
              : mintAssertion({ role: "admin" }),
        }),
    },
  });
  const send = (method, headers) =>
    fetch(`${base}${ADMIN_SETTING}`, {
      method,
      headers: { "content-type": "application/json", ...headers },
      body: method === "GET" ? undefined : ADMIN_DOC,
    });
  const byKey = await send("PUT", KEY);
  assert.equal(byKey.status, 403);
  assert.deepEqual(
    { ...(await byKey.json()), requestId: undefined },
    { ...REFUSED, requestId: undefined },
  );
  assert.equal(calls.upstream.length, 0, "the key's write never reached EE");
  assert.equal((await send("GET", KEY)).status, 200, "a key reads the setting");
  assert.equal(calls.upstream.length, 1);
  assert.equal((await send("PUT", { authorization: BROWSER })).status, 200);
  assert.equal(calls.upstream.length, 2);
  assert.equal(
    claimsOf(
      calls.upstream[1].init.headers.authorization.slice("Bearer ".length),
    ).auth_method,
    "session",
  );
  const member = await send("PUT", { authorization: MEMBER });
  assert.equal(member.status, 403);
  assert.equal((await member.json()).error, "omega_role_not_permitted");
  assert.equal(calls.upstream.length, 2, "a member's write never reached EE");
});

test("a presented assertion that says api_key is refused too: the decision reads the verified claims, not the header kind", async (t) => {
  const { base, calls } = await startGateway(t, { config: configFor(t) });
  const response = await fetch(`${base}${DECISION}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${mintKeyAssertion()}`,
      "content-type": "application/json",
    },
    body: "{}",
  });
  assert.equal(response.status, 403);
  assert.equal((await response.json()).error, REFUSED.error);
  assert.equal(calls.upstream.length, 0);
  // A presented session assertion on the same verb is forwarded.
  const allowed = await fetch(`${base}${DECISION}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      "content-type": "application/json",
    },
    body: "{}",
  });
  assert.equal(allowed.status, 200);
  assert.equal(calls.upstream.length, 1);
});

test("a refused verb spends no rate token and is answered before its body is read", async (t) => {
  // One write per user: if the key's refusal had spent it, the browser's write would be 429.
  const one = [{ scope: "user", capacity: 1, perSecond: 0.001 }];
  const limiter = createRateLimiter({
    classes: {
      read: one,
      write: one,
      "model-start": one,
      "public-share": [{ scope: "ip", capacity: 1, perSecond: 1 }],
    },
  });
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    rateLimiter: limiter,
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion()
            : mintAssertion(),
        }),
    },
  });
  for (let i = 0; i < 3; i++) {
    const byKey = await fetch(`${base}${SETTINGS}`, {
      method: "PUT",
      headers: { ...KEY, "content-type": "application/json" },
      body: SETTINGS_DOC,
    });
    assert.equal(byKey.status, 403);
  }
  // The same user (the helpers' sub) by browser: still has its one write.
  const byBrowser = await fetch(`${base}${SETTINGS}`, {
    method: "PUT",
    headers: {
      authorization: BROWSER,
      "content-type": "application/json",
    },
    body: SETTINGS_DOC,
  });
  assert.equal(byBrowser.status, 200);
  assert.equal(calls.upstream.length, 1);

  // A key's body that never ends still gets its 403: nothing waited for the body.
  const port = new URL(base).port;
  const answer = await new Promise((resolve, reject) => {
    const request = http.request(
      {
        host: "127.0.0.1",
        port,
        method: "POST",
        path: DECISION,
        headers: {
          ...KEY,
          "content-type": "application/json",
          "transfer-encoding": "chunked",
        },
      },
      (response) => {
        response.resume();
        response.on("end", () => {
          request.destroy();
          resolve(response.statusCode);
        });
      },
    );
    request.on("error", (error) =>
      error.code === "ECONNRESET" ? undefined : reject(error),
    );
    request.write('{"decision":');
  });
  assert.equal(answer, 403);
  assert.equal(calls.upstream.length, 1);
});

test("a Future AGI API key cannot mint a channel token; a session can, through the gateway", async (t) => {
  const MINT = "/workspace/x-fixture/rooms/room-1/door/channel";
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    ...withSessionRoutes({ existing: [CHANNEL_MINT] }),
    handler: {
      exchange: (init) =>
        json({
          accessToken: init.headers["x-api-key"]
            ? mintKeyAssertion()
            : mintAssertion(),
        }),
    },
  });
  const mint = (headers) =>
    fetch(`${base}${MINT}`, { method: "POST", headers });
  // By key (exchanged, then refused on its verified `api_key` claims): 403, and EE never sees it.
  const byKey = await mint(KEY);
  assert.equal(byKey.status, 403);
  assert.deepEqual(
    { ...(await byKey.json()), requestId: undefined },
    { ...REFUSED, requestId: undefined },
  );
  // A presented assertion that says api_key is refused the same way.
  const byKeyAssertion = await mint({
    authorization: `Bearer ${mintKeyAssertion()}`,
  });
  assert.equal(byKeyAssertion.status, 403);
  assert.equal(calls.upstream.length, 0, "no key mint reached EE");
  // The Console's path: the person's browser session, exchanged for a session assertion, is forwarded to EE.
  const bySession = await mint({ authorization: BROWSER });
  assert.equal(bySession.status, 200);
  assert.equal(calls.upstream.length, 1);
  assert.equal(
    claimsOf(
      calls.upstream[0].init.headers.authorization.slice("Bearer ".length),
    ).auth_method,
    "session",
  );
  // The decision reads the verified claims: a presented session assertion is forwarded too.
  assert.equal(
    (await mint({ authorization: `Bearer ${mintAssertion()}` })).status,
    200,
  );
  assert.equal(calls.upstream.length, 2);
});
