// The synthetic channel routes take only a channel token. The gateway learns it
// from the mint response, binds it to the mint's scope and claims, renews or
// forgets it in step with the upstream, and never accepts it on another route
// or writes it to a log. The gateway uses real sockets and a recording stub.
import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { loadConfig } from "../src/policy.mjs";
import { bindingPrefixFor } from "../src/channel-token/manifest-credential.mjs";
import { createChannelBindings } from "../src/channel-token/bindings.mjs";
import { redactSecrets } from "../src/channel-token/redact.mjs";
import { stderrSink } from "../src/refusal-log.mjs";
import {
  cloudEnv,
  fixtureManifest,
  json,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";

const bareToken = () => randomBytes(32).toString("base64url");
const tokens = new Map();
function tokenOf(label) {
  if (!tokens.has(label)) tokens.set(label, `cct_${bareToken()}`);
  return tokens.get(label);
}
const A = tokenOf("a");
const ALPHA = "/workspace/x-fixture/alpha";
const base = (conversation) =>
  `/workspace/x-fixture/rooms/${conversation}/door`;
const mintPath = (conversation) => `${base(conversation)}/channel`;
const livePath = (conversation) => `${base(conversation)}/live`;
const inputPath = (conversation, port) =>
  `${base(conversation)}/ports/${port}/input`;
const live = (conversation, token) =>
  `${livePath(conversation)}?token=${token}&cursor=0`;
const input = (conversation, token, port = "port-1") =>
  `${inputPath(conversation, port)}?token=${token}`;

function fixtureWithScopedInput(edit = (raw) => raw) {
  return fixtureManifest((raw) => {
    raw.params.portId = raw.params.id;
    const inputRoute = raw.routes.find(
      (route) =>
        route.method === "POST" && route.path === `${base("{id}")}/input`,
    );
    inputRoute.path = inputPath("{id}", "{portId}");
    return edit(raw);
  });
}
const CHANNEL_FIXTURE = fixtureWithScopedInput();

/** Fake EE answers a mint for the requested scope and delegates channel responses. */
function stubEe({ token = A, ttlMs = 60_000, channel } = {}) {
  return (url, init) => {
    const { pathname } = new URL(url);
    const conversationId = pathname.split("/").at(-3);
    if (init.method === "POST" && pathname === mintPath(conversationId)) {
      return json(
        {
          schemaVersion: "omega-conversation-computer/v1",
          channel: {
            token,
            conversationId,
            computerId: "cmp_1",
            generation: "cmp_1",
            expiresAt: new Date(Date.now() + ttlMs).toISOString(),
            ttlSeconds: 60,
            renewEverySeconds: 20,
          },
        },
        201,
      );
    }
    if (channel) return channel(url, init);
    return json({
      schemaVersion: "omega-conversation-computer/v1",
      acceptedBytes: 1,
    });
  };
}

async function gatewayWith(
  t,
  upstream,
  { log, manifest = CHANNEL_FIXTURE, refusalLog } = {},
) {
  const config = loadConfig(cloudEnv(t));
  const lines = [];
  const started = await startGateway(t, {
    config,
    manifest,
    handler: { upstream },
    log: log ?? ((record) => lines.push(JSON.stringify(record))),
    refusalLog: refusalLog ?? ((entry) => lines.push(JSON.stringify(entry))),
  });
  const call = (method, target, { key = true, headers = {}, body } = {}) =>
    fetch(`${started.base}${target}`, {
      method,
      headers: {
        ...(key ? { authorization: `Bearer ${mintAssertion()}` } : {}),
        ...(body ? { "content-type": "application/json" } : {}),
        ...headers,
      },
      body,
    });
  return { ...started, call, lines, config };
}

test("the gateway compiles the credential field strictly and binds every channel route to exactly one mint", () => {
  const manifest = CHANNEL_FIXTURE;
  const channel = manifest.routes.filter(
    (route) => route.credential === "channel",
  );
  assert.deepEqual(
    channel.map((route) => `${route.method} ${route.path}`).sort(),
    [`GET ${livePath("{id}")}`, `POST ${inputPath("{id}", "{portId}")}`],
  );
  const mints = manifest.routes.filter(
    (route) => route.credential === "channel-mint",
  );
  assert.deepEqual(
    mints.map((route) => `${route.method} ${route.path}`),
    [`POST ${mintPath("{id}")}`],
  );
  for (const route of channel)
    assert.equal(bindingPrefixFor(manifest, route), base("{id}"));

  const broken = (mutate) => () =>
    fixtureWithScopedInput((copy) => {
      mutate(copy);
      return copy;
    });
  const at = (copy, method, path) =>
    copy.routes.find((route) => route.method === method && route.path === path);
  assert.throws(
    broken((m) => {
      m.routes[0].credential = "cookie";
    }),
    /unknown credential/,
  );
  assert.throws(
    broken((m) => {
      m.routes[0].credential = "key";
    }),
    /unknown credential/,
  );
  assert.throws(
    broken((m) => {
      m.eeOnly[0].credential = "channel";
    }),
    /wrong manifest list/,
  );
  assert.throws(
    broken((m) => {
      m.routes[0].credential = "channel";
    }),
    /exactly one channel mint/,
  );
  assert.throws(
    broken((m) => {
      delete at(m, "POST", mintPath("{id}")).credential;
    }),
    /exactly one channel mint/,
  );
  assert.throws(
    broken((m) => {
      m.routes.push({
        ...at(m, "POST", mintPath("{id}")),
        path: `${base("{id}")}/second-mint`,
      });
    }),
    /exactly one channel mint/,
  );
  assert.throws(
    broken((m) => {
      at(m, "POST", mintPath("{id}")).method = "PUT";
    }),
    /must be a POST/,
  );
  assert.throws(
    broken((m) => {
      for (const route of m.routes)
        if (route.credential === "channel") delete route.credential;
    }),
    /binds no channel route/,
  );
  assert.throws(
    broken((m) => {
      m.routes[0].rate = "channel";
    }),
    /channel rate class/,
  );
  assert.throws(
    broken((m) => {
      at(m, "POST", inputPath("{id}", "{portId}")).rate = "write";
    }),
    /channel rate class/,
  );
});

test("a minted token admits its conversation's channel routes, with the token alone, and EE sees no assertion", async (t) => {
  const { call, calls } = await gatewayWith(t, stubEe());
  const minted = await call("POST", mintPath("c-1"));
  assert.equal(minted.status, 201);
  assert.ok(
    (await minted.json()).channel.token === A,
    "EE's answer reaches the browser unchanged",
  );
  const before = calls.upstream.length;
  const body = JSON.stringify({ data: "bHM=" });
  const ports = ["port-1", "port-2"];
  // The mint binds the parent parameter, not the descendant port parameter.
  for (const [index, port] of ports.entries()) {
    const sent = await call("POST", input("c-1", A, port), {
      key: false,
      body,
    });
    assert.equal(sent.status, 200, port);
    assert.equal(calls.upstream.length, before + index + 1);
    const forwarded = calls.upstream.at(-1);
    const url = new URL(forwarded.url);
    assert.equal(url.pathname, `${base("c-1")}/ports/${port}/input`);
    assert.ok(
      url.searchParams.get("token") === A,
      "EE receives the token unchanged",
    );
    assert.ok(
      forwarded.init.headers.authorization === undefined,
      "no host assertion travels with a channel request",
    );
    assert.equal(forwarded.init.body.toString(), body);
  }
  assert.equal(calls.exchange.length, 0);
});

test("a host key is never admitted on a channel route, and is never spent there", async (t) => {
  const { call, calls } = await gatewayWith(t, stubEe());
  await call("POST", mintPath("c-1"));
  const upstream = calls.upstream.length;
  const basic = Buffer.from(`fixture:${bareToken()}`).toString("base64");
  for (const [credential, authorization] of [
    ["host assertion", `Bearer ${mintAssertion()}`],
    ["browser bearer", `Bearer ${bareToken()}`],
    ["channel bearer", `Bearer ${A}`],
    ["Basic", `Basic ${basic}`],
  ]) {
    for (const [name, method, target] of [
      ["stream with token", "GET", live("c-1", A)],
      ["input with token", "POST", input("c-1", A)],
      ["stream without token", "GET", livePath("c-1")],
    ]) {
      const answer = await call(method, target, {
        key: false,
        headers: { authorization },
      });
      assert.equal(answer.status, 401, `${credential}: ${name}`);
      assert.deepEqual(
        await answer.json().then(({ error, reason }) => ({ error, reason })),
        {
          error: "channel_token_invalid",
          reason: "credential_on_channel_route",
        },
      );
    }
  }
  assert.equal(calls.upstream.length, upstream, "nothing reached EE");
  assert.equal(calls.exchange.length, 0, "no browser token was exchanged");
});

test("a token is refused for another conversation, when unknown or malformed, and after it expires", async (t) => {
  const { call, calls } = await gatewayWith(t, stubEe({ ttlMs: 1_500 }));
  await call("POST", mintPath("c-1"));
  const upstream = calls.upstream.length;
  const other = await call("GET", live("c-2", A), { key: false });
  assert.equal(other.status, 404);
  assert.equal((await other.json()).reason, "channel_token_other_scope");
  assert.equal(
    (await call("GET", live("c-1", tokenOf("b")), { key: false })).status,
    401,
  );
  const short = `cct_${randomBytes(4).toString("base64url")}`;
  for (const [name, target] of [
    ["short token", `${livePath("c-1")}?token=${short}`],
    ["duplicate token", `${live("c-1", A)}&token=${A}`],
    ["missing token", livePath("c-1")],
  ]) {
    const answer = await call("GET", target, { key: false });
    assert.equal(answer.status, 401, name);
    assert.equal((await answer.json()).reason, "malformed_channel_token", name);
  }
  for (const name of ["TOKEN", "access_token"]) {
    const target = `${live("c-1", A)}&${name}=${bareToken()}`;
    assert.equal((await call("GET", target, { key: false })).status, 400, name);
  }
  assert.equal(calls.upstream.length, upstream, "none of them reached EE");
  assert.equal(
    (await call("POST", input("c-1", A), { key: false, body: "{}" })).status,
    200,
  );
  await new Promise((resolve) => setTimeout(resolve, 1_600));
  const expired = await call("POST", input("c-1", A), {
    key: false,
    body: "{}",
  });
  assert.equal(expired.status, 401);
  assert.equal((await expired.json()).reason, "expired_channel_token");
  assert.equal(calls.upstream.length, upstream + 1);
});

test("the token is never accepted on any other route, as a query or as a bearer", async (t) => {
  // The route wall rejects unlisted pairs before checking the bearer. Admit
  // these adjacent host-key routes so the test exercises the credential check.
  const siblingRoutes = [
    ["GET", base("{id}")],
    ["GET", `${base("{id}")}/info`],
    ["PUT", `${base("{id}")}/labels/{id}`],
  ];
  const manifest = fixtureWithScopedInput((raw) => {
    for (const [method, path] of siblingRoutes) {
      const kind = method === "GET" ? "read" : "write";
      raw.routes.push({
        method,
        path,
        role: "member",
        body: method === "GET" ? "none" : "json",
        timeout: kind,
        rate: kind,
      });
    }
    return raw;
  });
  const { call, calls } = await gatewayWith(t, stubEe(), { manifest });
  await call("POST", mintPath("c-1"));
  const upstream = calls.upstream.length;
  for (const [method, path] of [
    ...siblingRoutes.map(([verb, template]) => [
      verb,
      template.replaceAll("{id}", "c-1"),
    ]),
    ["POST", mintPath("c-1")],
    ["GET", "/workspace/x-fixture/beta/x-1"],
    ["GET", ALPHA],
  ]) {
    const query = await call(method, `${path}?token=${A}`, { key: false });
    assert.equal(query.status, 400, `${method} ${path}?token`);
    assert.equal((await query.json()).error, "credential_in_query");
    const bearer = await call(method, path, {
      key: false,
      headers: { authorization: `Bearer ${A}` },
    });
    assert.equal(bearer.status, 401, `${method} ${path} bearer`);
    assert.deepEqual(
      await bearer.json().then(({ error, reason }) => ({ error, reason })),
      { error: "channel_token_invalid", reason: "channel_token_as_bearer" },
    );
  }
  assert.equal(calls.upstream.length, upstream);
  assert.equal(
    calls.exchange.length,
    0,
    "a channel token is never sent to the session exchange",
  );
});

test("a renewal on the token's own stream keeps it; EE's refusal or the stream's end forgets it", async (t) => {
  let phase = "renew";
  const channel = (url) => {
    const { pathname } = new URL(url);
    if (pathname === livePath(pathname.split("/").at(-3))) {
      const frames =
        phase === "renew"
          ? `event: ready\ndata: {}\n\nevent: output\nid: 3\ndata: {"data":"${"QQ".repeat(4000)}"}\n\nevent: channel\ndata: {"expiresAt":"${new Date(Date.now() + 60_000).toISOString()}"}\n\n`
          : 'event: end\ndata: {"code":"computer_stopped","message":"The run ended."}\n\n';
      return new Response(frames, {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      });
    }
    return phase === "refuse"
      ? json({ error: { code: "channel_token_invalid" } }, 401)
      : json({ acceptedBytes: 1 });
  };
  const { call, calls } = await gatewayWith(
    t,
    stubEe({ ttlMs: 1_500, channel }),
  );
  await call("POST", mintPath("c-1"));
  const stream = await call("GET", live("c-1", A), { key: false });
  const text = await stream.text();
  assert.match(text, /event: channel/);
  assert.ok(
    text.includes("QQ".repeat(4000)),
    "output passes through unbuffered and whole",
  );
  await new Promise((resolve) => setTimeout(resolve, 1_600));
  assert.equal(
    (await call("POST", input("c-1", A), { key: false, body: "{}" })).status,
    200,
    "renewed past the mint's expiry",
  );
  phase = "refuse";
  assert.equal(
    (await call("POST", input("c-1", A), { key: false, body: "{}" })).status,
    401,
  );
  const upstream = calls.upstream.length;
  const after = await call("POST", input("c-1", A), { key: false, body: "{}" });
  assert.equal((await after.json()).reason, "unknown_channel_token");
  assert.equal(
    calls.upstream.length,
    upstream,
    "forgotten: refused at the gateway",
  );
  // A second token, ended by its stream.
  phase = "renew";
  const { call: call2 } = await gatewayWith(
    t,
    stubEe({
      token: tokenOf("c"),
      channel: (url) => ((phase = "end"), channel(url)),
    }),
  );
  await call2("POST", mintPath("c-3"));
  phase = "end";
  await (await call2("GET", live("c-3", tokenOf("c")), { key: false })).text();
  assert.equal(
    (
      await (
        await call2("POST", input("c-3", tokenOf("c")), {
          key: false,
          body: "{}",
        })
      ).json()
    ).reason,
    "unknown_channel_token",
  );
});

test("a channel request is limited by the minting key's own bucket, at a shell's pace (the channel class)", async (t) => {
  const { call } = await gatewayWith(t, stubEe());
  await call("POST", mintPath("c-1"));
  // Typing: 60 inputs in about 3 s (20 a second, a brisk typist) all pass; the write class
  // (5/s, burst 10) would have refused most of them and cut the shell.
  const typed = [];
  for (let i = 0; i < 60; i += 1) {
    typed.push(
      (await call("POST", input("c-1", A), { key: false, body: "{}" })).status,
    );
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.deepEqual([...new Set(typed)], [200], typed.join(","));
  // A flood is still limited, by the minting key's own user and workspace bucket.
  const flood = await Promise.all(
    Array.from({ length: 160 }, () =>
      call("POST", input("c-1", A), { key: false, body: "{}" }).then(
        (r) => r.status,
      ),
    ),
  );
  assert.ok(
    flood.includes(429),
    "the channel class (40/s, burst 120) refuses a flood",
  );
});

test("no token value reaches a gateway log line, and both default sinks redact one", async (t) => {
  const { call, lines } = await gatewayWith(t, stubEe());
  await call("POST", mintPath("c-1"));
  await call("GET", live("c-1", A), { key: false });
  await call("GET", live("c-2", A), { key: false });
  await call("GET", `${ALPHA}?token=${A}`, { key: false });
  await call("GET", live("c-1", A), {
    key: false,
    headers: { authorization: `Bearer ${bareToken()}` },
  });
  assert.equal(lines.length, 8, "five access lines and three refusal lines");
  assert.equal(
    lines.filter((line) => line.includes(A) || /token=[^\[]/.test(line)).length,
    0,
  );
  const written = [];
  const write = process.stderr.write;
  process.stderr.write = (chunk) => {
    written.push(String(chunk));
    return true;
  };
  try {
    stderrSink(JSON.stringify({ path: `${ALPHA}?token=${A}`, raw: A }));
  } finally {
    process.stderr.write = write;
  }
  assert.equal(written.join("").includes(A), false);
  assert.ok(
    /cursor=1&token=\[redacted\]&b=2/.test(
      redactSecrets(`GET ${ALPHA}?cursor=1&token=${A}&b=2`),
    ),
    "redaction preserves the surrounding query parameters",
  );
});

test("the bindings store keeps digests only, honours expiry and renewal, and stays bounded", () => {
  let now = 1_000_000;
  const store = createChannelBindings({ now: () => now, maxEntries: 3 });
  const at = (ms) => new Date(ms).toISOString();
  assert.equal(
    store.remember({
      token: A,
      prefix: base("{id}"),
      bound: { id: "c-1" },
      expiresAt: at(now + 60_000),
      claims: { sub: "u", secret: bareToken() },
    }),
    true,
  );
  assert.equal(
    store.remember({
      token: tokenOf("x"),
      prefix: base("{id}"),
      bound: { id: "c-1" },
      expiresAt: at(now - 1),
      claims: {},
    }),
    false,
  );
  assert.deepEqual(store.find(A).claims, { sub: "u" });
  assert.equal(
    JSON.stringify([...Object.values(store.find(A))]).includes(A),
    false,
  );
  now += 61_000;
  assert.deepEqual(store.find(A), { expired: true });
  assert.equal(store.find(A), undefined);
  store.remember({
    token: A,
    prefix: base("{id}"),
    bound: { id: "c-1" },
    expiresAt: at(now + 1_000),
    claims: {},
  });
  store.renew(A, at(now + 60_000));
  now += 30_000;
  assert.ok(store.find(A));
  store.forget(A);
  assert.equal(store.find(A), undefined);
  for (const fill of ["d", "e", "f", "g"])
    store.remember({
      token: tokenOf(fill),
      prefix: base("{id}"),
      bound: { id: "c" },
      expiresAt: at(now + 60_000),
      claims: {},
    });
  assert.ok(store.size() <= 3);
  assert.equal(store.find(tokenOf("d")), undefined, "the oldest went first");
});

test("one principal holds at most 8 bindings per computer, as EE does; the oldest goes and nobody else's", () => {
  let now = 2_000_000;
  const store = createChannelBindings({ now: () => now, maxEntries: 100 });
  const at = (ms) => new Date(ms).toISOString();
  const mint = (fill, sub, computerId) =>
    store.remember({
      token: tokenOf(fill),
      prefix: base("{id}"),
      bound: { id: "c-1" },
      computerId,
      expiresAt: at(now + 60_000),
      claims: { sub, org_id: "o", workspace_id: "w" },
    });
  // Another person's binding on the same computer, and the same person's on another computer, first.
  assert.equal(mint("Z", "other", "cmp_1"), true);
  assert.equal(mint("Y", "u", "cmp_2"), true);
  const mine = "abcdefghi".split("");
  for (const fill of mine) {
    assert.equal(mint(fill, "u", "cmp_1"), true);
    now += 10;
  }
  assert.equal(
    store.heldBy({ sub: "u", org_id: "o", workspace_id: "w" }, "cmp_1"),
    8,
  );
  assert.equal(
    store.find(tokenOf("a")),
    undefined,
    "the ninth mint retired the oldest, as EE's ninth mint does",
  );
  for (const fill of mine.slice(1))
    assert.ok(store.find(tokenOf(fill))?.claims, `binding ${fill} stays`);
  assert.ok(
    store.find(tokenOf("Z")),
    "another person's binding on the same computer stays",
  );
  assert.ok(
    store.find(tokenOf("Y")),
    "the same person's binding on another computer stays",
  );
  assert.equal(store.size(), 10);
  // Forgetting and expiry leave the per-principal index in step: a freed slot is reused, nothing older is dropped.
  store.forget(tokenOf("b"));
  assert.equal(
    store.heldBy({ sub: "u", org_id: "o", workspace_id: "w" }, "cmp_1"),
    7,
  );
  assert.equal(mint("j", "u", "cmp_1"), true);
  assert.ok(
    store.find(tokenOf("c")),
    "a slot freed by forget is used before the oldest is retired",
  );
  now += 61_000;
  assert.deepEqual(store.find(tokenOf("c")), { expired: true });
  assert.equal(
    store.heldBy({ sub: "u", org_id: "o", workspace_id: "w" }, "cmp_1"),
    7,
  );
  for (const fill of "klmnopqr".split("")) mint(fill, "u", "cmp_1");
  assert.equal(
    store.heldBy({ sub: "u", org_id: "o", workspace_id: "w" }, "cmp_1"),
    8,
  );
  assert.ok(store.find(tokenOf("r")) && store.find(tokenOf("k")));
  // A token's value is never part of what an entry holds.
  assert.equal(
    JSON.stringify(store.find(tokenOf("r"))).includes(tokenOf("r")),
    false,
  );
});
