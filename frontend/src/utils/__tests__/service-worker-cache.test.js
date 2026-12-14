import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";

const worker = readFileSync("public/service-worker.js", "utf8");
const ORIGIN = "https://app.example.test";

function okResponse() {
  return {
    ok: true,
    clone() {
      return this;
    },
  };
}

// Run the shipped worker with its browser globals stubbed, send it one
// successful same-origin GET for `address`, and return the cache keys stored.
async function storedKeysFor(address) {
  const listeners = {};
  const stored = [];
  const cache = {
    put(request) {
      stored.push(request.url);
      return Promise.resolve();
    },
  };
  runInNewContext(worker, {
    URL,
    self: {
      location: { origin: ORIGIN },
      addEventListener(type, listener) {
        listeners[type] = listener;
      },
      skipWaiting() {},
      clients: { claim: () => Promise.resolve() },
    },
    caches: {
      open: () => Promise.resolve(cache),
      match: () => Promise.resolve(undefined),
      keys: () => Promise.resolve([]),
    },
    fetch: () => Promise.resolve(okResponse()),
    Response: function Response() {},
  });

  let pending = null;
  listeners.fetch({
    request: { method: "GET", url: address, mode: "navigate" },
    respondWith(promise) {
      pending = promise;
    },
  });
  if (pending) await pending;
  return stored;
}

describe("service worker cache", () => {
  it("stores an ordinary page for offline use", async () => {
    const page = `${ORIGIN}/auth/jwt/login?returnTo=%2Fdashboard`;

    expect(await storedKeysFor(page)).toEqual([page]);
  });

  it.each(["aws_link_code", "onboarding_token", "onboarding_gcp_token"])(
    "never stores a page whose address carries %s",
    async (name) => {
      const page = `${ORIGIN}/auth/jwt/login?returnTo=%2Fdashboard&${name}=synthetic-code`;

      expect(await storedKeysFor(page)).toEqual([]);
    },
  );
});
