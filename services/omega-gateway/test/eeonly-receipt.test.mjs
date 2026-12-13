// W2 receipt: exercise the real HTTP handler, not just decideRoute. Never
// substitute zero forwards for the stronger all-method typed-refusal contract:
// a locally successful OPTIONS response must leave that assertion red.
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { createGateway } from "../src/server.mjs";
import { loadConfig } from "../src/config.mjs";
import { createRateLimiter } from "../src/ratelimit.mjs";
import {
  cloudEnv,
  fixtureManifest,
  fixtureManifestSource,
  fixturePolicy,
  json,
  mintAssertion,
  REMOTE,
} from "./helpers.mjs";

// The synthetic fixture manifest (test/fixtures/) the gateway is started with: EE's real route
// list is loaded at runtime and never read by a test.
const manifest = fixtureManifestSource();
// An eeOnly path of the fixture, and a path under it no manifest entry names.
const EE_ONLY = "/x-fixture-ee/gamma";
// A member GET route of the fixture: the admitted control.
const ADMITTED = "/workspace/x-fixture/alpha";
// The same method matrix as wall.test.mjs. TRACE uses node:http because fetch
// rejects it client-side. This is not a claim about all arbitrary HTTP tokens.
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
const SAMPLE = {
  id: "id-1",
  workspaceId: "33333333-3333-4333-8333-333333333333",
};
function concrete(template) {
  return template.replace(/\{([^}]+)\}/g, (_, name) => {
    assert.ok(Object.hasOwn(SAMPLE, name), `Missing sample for ${name}`);
    return SAMPLE[name];
  });
}

function request(port, method, path) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        host: "127.0.0.1",
        port,
        method,
        path: `/omega/api${path}`,
        agent: false,
        headers: {
          authorization: "Bearer browser-session",
          origin: "https://futureagi.example.test",
          "content-type": "application/json",
        },
      },
      (res) => {
        const chunks = [];
        res.on("error", reject);
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => {
          try {
            const text = Buffer.concat(chunks).toString("utf8");
            resolve({
              status: res.statusCode,
              body: text ? JSON.parse(text) : null,
            });
          } catch (error) {
            reject(error);
          }
        });
      },
    );
    req.on("error", reject);
    req.setTimeout(5000, () =>
      req.destroy(new Error("Loopback request timed out")),
    );
    req.end(
      ["POST", "PUT", "PATCH", "DELETE"].includes(method) ? "{}" : undefined,
    );
  });
}

async function fixture(t) {
  const calls = { exchange: [], upstream: [], forwarded: [], refusals: [] };
  const config = loadConfig(
    cloudEnv(t, {
      OMEGA_GATEWAY_BASE_PATH: "/omega/api",
      OMEGA_ALLOWED_ORIGINS: "https://futureagi.example.test",
    }),
  );
  // A deliberately accepting recorder. Direct controls use this exact same
  // function: no nonexistent-route stub can manufacture the gateway refusal.
  const upstream = async (url, init) => {
    assert.equal(new URL(url).origin, REMOTE);
    const received = { method: init.method, path: new URL(url).pathname };
    calls.upstream.push(received);
    return json({ ok: true, received });
  };
  const gateway = createGateway({
    config,
    rateLimiter: createRateLimiter(),
    log: () => {},
    manifest: fixtureManifest(),
    routePolicy: fixturePolicy(),
    refusalLog: (entry) => calls.refusals.push(entry),
    fetchImpl: async (url, init) => {
      if (url === config.exchangeUrl) {
        calls.exchange.push({ method: init.method });
        assert.equal(init.headers.authorization, "Bearer browser-session");
        return json({ accessToken: mintAssertion() });
      }
      calls.forwarded.push({ method: init.method, url });
      return upstream(url, init);
    },
  });
  t.after(async () => {
    gateway.app.closeAllConnections();
    if (gateway.app.listening)
      await new Promise((resolve) => gateway.app.close(resolve));
    gateway.rateLimiter.close();
    await gateway.exporter.shutdown();
  });
  await new Promise((resolve, reject) => {
    gateway.app.once("error", reject);
    gateway.app.listen(0, "127.0.0.1", resolve);
  });
  return {
    calls,
    upstream,
    call: (method, path) => request(gateway.app.address().port, method, path),
  };
}

test("W2 eeOnly browser-session receipt through the real handler", async (t) => {
  assert.equal(manifest.routes.length, 25);
  assert.equal(manifest.eeOnly.length, 2);
  for (const entry of manifest.eeOnly)
    assert.ok(METHODS.includes(entry.method));
  const { calls, upstream, call } = await fixture(t);

  for (const method of METHODS) {
    await t.test(
      `${method}: all ${manifest.eeOnly.length} eeOnly entries are typed refusals with zero forwarding`,
      async (t) => {
        let typedRefusals = 0;
        const statuses = {};
        for (const entry of manifest.eeOnly) {
          const path = concrete(entry.path);
          const before = calls.refusals.length;
          const answer = await call(method, path);
          statuses[answer.status] = (statuses[answer.status] ?? 0) + 1;
          assert.equal(
            calls.upstream.length,
            0,
            `${method} ${path} reached upstream`,
          );
          assert.equal(
            calls.forwarded.length,
            0,
            `${method} ${path} attempted forwarding`,
          );
          assert.equal(
            calls.exchange.length,
            0,
            `${method} ${path} reached exchange`,
          );
          // HTTP suppresses HEAD response bodies. Its actual typed refusal is
          // checked in the real handler's refusal log, not fabricated in the test.
          const refusal =
            calls.refusals.length === before + 1 ? calls.refusals.at(-1) : null;
          const typed =
            refusal?.status === 403 &&
            refusal.error === "route_not_allowed" &&
            refusal.reason === "route_not_in_manifest" &&
            refusal.method === method &&
            refusal.path === `/omega/api${path}`;
          const bodyMatches =
            method === "HEAD"
              ? answer.body === null
              : answer.body?.error === "route_not_allowed" &&
                answer.body?.reason === "route_not_in_manifest";
          if (answer.status === 403 && typed && bodyMatches) typedRefusals += 1;
        }
        t.diagnostic(
          JSON.stringify({
            method,
            entries: manifest.eeOnly.length,
            statuses,
            typedRefusals,
            upstreamRequests: calls.upstream.length,
            exchanges: calls.exchange.length,
          }),
        );
        assert.equal(
          typedRefusals,
          manifest.eeOnly.length,
          `${method}: zero forwarding is insufficient; every entry must have a typed 403 refusal`,
        );
      },
    );
  }

  await t.test(
    "the eeOnly path, paths under it and unlisted /x-fixture-ee and /os paths are closed",
    async () => {
      for (const method of ["GET", "POST"]) {
        assert.ok(
          manifest.eeOnly.some(
            (entry) => entry.method === method && entry.path === EE_ONLY,
          ),
        );
      }
      for (const prefix of ["/x-fixture-ee", "/os"])
        assert.equal(
          manifest.routes.some(
            (entry) =>
              entry.path === prefix || entry.path.startsWith(`${prefix}/`),
          ),
          false,
        );
      for (const [method, path] of [
        ["GET", EE_ONLY],
        ["DELETE", `${EE_ONLY}/id-1`],
        ["GET", "/x-fixture-ee"],
        ["GET", "/x-fixture-ee/w2-unlisted-probe"],
        ["GET", "/os/memory/events"],
        ["GET", "/os"],
        ["GET", "/os/w2-unlisted-probe"],
      ]) {
        const answer = await call(method, path);
        assert.equal(answer.status, 403, `${method} ${path}`);
        assert.equal(answer.body.error, "route_not_allowed");
        assert.equal(answer.body.reason, "route_not_in_manifest");
        assert.equal(calls.upstream.length, 0);
        assert.equal(calls.forwarded.length, 0);
        assert.equal(calls.exchange.length, 0);
      }
    },
  );

  await t.test(
    "admitted browser-session control is exchanged and forwarded exactly once",
    async () => {
      const answer = await call("GET", ADMITTED);
      assert.equal(answer.status, 200);
      assert.deepEqual(answer.body, {
        ok: true,
        received: { method: "GET", path: ADMITTED },
      });
      assert.deepEqual(calls.exchange, [{ method: "POST" }]);
      assert.deepEqual(calls.forwarded, [
        { method: "GET", url: `${REMOTE}${ADMITTED}` },
      ]);
      assert.deepEqual(calls.upstream, [{ method: "GET", path: ADMITTED }]);
    },
  );

  await t.test(
    "direct-upstream controls accept every eeOnly path by every matrix method",
    async () => {
      const before = calls.upstream.length;
      for (const entry of manifest.eeOnly) {
        for (const method of METHODS) {
          const path = concrete(entry.path);
          const response = await upstream(`${REMOTE}${path}`, { method });
          assert.equal(response.status, 200);
          assert.deepEqual(await response.json(), {
            ok: true,
            received: { method, path },
          });
          assert.deepEqual(calls.upstream.at(-1), { method, path });
        }
      }
      assert.equal(
        calls.upstream.length - before,
        manifest.eeOnly.length * METHODS.length,
      );
      assert.equal(
        calls.forwarded.length,
        1,
        "direct controls bypassed the gateway",
      );
    },
  );
});
