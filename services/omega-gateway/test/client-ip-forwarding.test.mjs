import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { loadConfig } from "../src/config.mjs";
import {
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  json,
  startGateway,
} from "./helpers.mjs";

function promoClaimSetup() {
  const policy = fixturePolicy((raw) => ({
    ...raw,
    products: {
      ...raw.products,
      routes: [
        ...raw.products.routes,
        {
          prefix: "/workspace/billing",
          product: "console",
        },
      ],
    },
  }));
  const manifest = fixtureManifest(
    (raw) => ({
      ...raw,
      routes: [
        ...raw.routes,
        {
          method: "POST",
          path: "/workspace/billing/bundle/promo/claim",
          role: "member",
          body: "json",
          timeout: "write",
          rate: "write",
        },
      ],
    }),
    policy,
  );
  return { policy, manifest };
}

test("forwards distinct derived browser client IPs via x-forwarded-for on /workspace/billing/bundle/promo/claim", async (t) => {
  const { policy, manifest } = promoClaimSetup();
  const { base, calls } = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        TRUSTED_PROXY_CIDRS: "127.0.0.1/32,::1/128",
      }),
    ),
    manifest,
    routePolicy: policy,
    handler: {
      upstream: () => json({ claimed: true }),
    },
  });

  const browserA = await fetch(`${base}/workspace/billing/bundle/promo/claim`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${randomBytes(24).toString("hex")}`,
      "content-type": "application/json",
      // Client prepends a spoofed address; trusted edge proxy appends real browser A IP.
      "x-forwarded-for": "10.9.9.9, 198.51.100.11",
    },
    body: JSON.stringify({ confirm: true }),
  });
  assert.equal(browserA.status, 200);

  const browserB = await fetch(`${base}/workspace/billing/bundle/promo/claim`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${randomBytes(24).toString("hex")}`,
      "content-type": "application/json",
      "x-forwarded-for": "10.8.8.8, 203.0.113.42",
    },
    body: JSON.stringify({ confirm: true }),
  });
  assert.equal(browserB.status, 200);

  assert.equal(calls.upstream.length, 2);
  const forwardedA = calls.upstream[0].init.headers["x-forwarded-for"];
  const forwardedB = calls.upstream[1].init.headers["x-forwarded-for"];
  assert.equal(forwardedA, "198.51.100.11");
  assert.equal(forwardedB, "203.0.113.42");
  assert.notEqual(forwardedA, forwardedB);
  assert.equal(forwardedA.includes(","), false);
  assert.equal(forwardedB.includes(","), false);
});

test("ignores spoofed x-forwarded-for on /workspace/billing/bundle/promo/claim when peer is untrusted", async (t) => {
  const { policy, manifest } = promoClaimSetup();
  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy: policy,
    handler: {
      upstream: () => json({ claimed: true }),
    },
  });

  const res = await fetch(`${base}/workspace/billing/bundle/promo/claim`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${randomBytes(24).toString("hex")}`,
      "content-type": "application/json",
      "x-forwarded-for": "203.0.113.99",
    },
    body: JSON.stringify({ confirm: true }),
  });
  assert.equal(res.status, 200);
  assert.equal(calls.upstream.length, 1);
  assert.match(
    calls.upstream[0].init.headers["x-forwarded-for"],
    /^(::ffff:)?127\.0\.0\.1$|^::1$/,
  );
  assert.notEqual(
    calls.upstream[0].init.headers["x-forwarded-for"],
    "203.0.113.99",
  );
});
