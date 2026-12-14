import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";

const source = readFileSync("public/service-worker.js", "utf8");
const ORIGIN = "https://app.example.com";

// Run the shipped worker with its globals stubbed and return a way to drive "fetch".
function loadWorker({ cacheControl = "", fetchFails = false } = {}) {
  const listeners = {};
  const stored = new Map();
  const deleted = [];
  const caches = {
    async open() {
      return {
        put(request, response) {
          stored.set(request.url, response);
        },
      };
    },
    async match(request) {
      return stored.get(request.url);
    },
    async keys() {
      return ["futureagi-v2", "futureagi-v3"];
    },
    async delete(name) {
      deleted.push(name);
      return true;
    },
  };
  const makeResponse = (body, init = {}) => ({
    ok: (init.status ?? 200) < 400,
    status: init.status ?? 200,
    body,
    // The worker reads headers.get("Cache-Control"); a Map has the same shape.
    headers: new Map([["Cache-Control", cacheControl]]),
    clone() {
      return this;
    },
  });
  runInNewContext(source, {
    URL,
    Promise,
    caches,
    Response: function Response(body, init) {
      return makeResponse(body, init);
    },
    fetch: async () => {
      if (fetchFails) throw new Error("offline");
      return makeResponse("network");
    },
    self: {
      location: { origin: ORIGIN },
      skipWaiting() {},
      clients: { claim: () => Promise.resolve() },
      addEventListener(type, listener) {
        listeners[type] = listener;
      },
    },
  });
  async function get(path) {
    let responded;
    listeners.fetch({
      request: { method: "GET", url: `${ORIGIN}${path}` },
      respondWith(promise) {
        responded = promise;
      },
    });
    return responded;
  }
  async function activate() {
    let done;
    listeners.activate({
      waitUntil(promise) {
        done = promise;
      },
    });
    await done;
  }
  return { get, activate, stored, deleted };
}

function okResponse() {
  return {
    ok: true,
    headers: new Map(),
    clone() {
      return this;
    },
  };
}

// Run the shipped worker with its browser globals stubbed, send it one
// successful same-origin navigation for `address`, and return the cache keys
// stored.
async function storedKeysFor(address) {
  const listeners = {};
  const stored = [];
  const cache = {
    put(request) {
      stored.push(request.url);
      return Promise.resolve();
    },
  };
  runInNewContext(source, {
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
  return { stored, handled: pending !== null };
}

describe("service worker cache", () => {
  it("caches the app shell and static assets without a query string", async () => {
    const sw = loadWorker();
    await sw.get("/dashboard");
    await sw.get("/assets/index-abc123.js");
    await sw.get("/assets/logo.svg");
    expect([...sw.stored.keys()]).toEqual([
      `${ORIGIN}/dashboard`,
      `${ORIGIN}/assets/index-abc123.js`,
      `${ORIGIN}/assets/logo.svg`,
    ]);
  });

  it("never stores a URL with a query string, such as an SSO callback token", async () => {
    const sw = loadWorker();
    await sw.get("/auth/sso/callback?sso_token=secret-token");
    await sw.get("/assets/logo.svg?v=2");
    expect(sw.stored.size).toBe(0);
  });

  it("never stores Omega responses", async () => {
    const sw = loadWorker();
    await sw.get("/omega/api/workspace/deployments");
    await sw.get("/omega/console/index.js");
    await sw.get("/omega");
    expect(sw.stored.size).toBe(0);
  });

  it("respects no-store and private responses", async () => {
    for (const cacheControl of ["no-store", "private, max-age=0", "max-age=60, No-Store"]) {
      const sw = loadWorker({ cacheControl });
      await sw.get("/dashboard");
      expect(sw.stored.size).toBe(0);
    }
    const sw = loadWorker({ cacheControl: "public, max-age=31536000, immutable" });
    await sw.get("/assets/index-abc123.js");
    expect(sw.stored.size).toBe(1);
  });

  it("deletes caches from earlier versions on activate", async () => {
    const sw = loadWorker();
    await sw.activate();
    expect(sw.deleted).toEqual(["futureagi-v2"]);
  });

  it("still answers from the cache when the network is down", async () => {
    const sw = loadWorker({ fetchFails: true });
    sw.stored.set(`${ORIGIN}/dashboard`, { body: "cached" });
    expect((await sw.get("/dashboard")).body).toBe("cached");
    expect((await sw.get("/other")).status).toBe(503);
  });
});

describe("service worker marketplace hand-off", () => {
  it("stores an ordinary page for offline use", async () => {
    const page = `${ORIGIN}/auth/jwt/login`;

    expect((await storedKeysFor(page)).stored).toEqual([page]);
  });

  it.each(["aws_link_code", "onboarding_token", "onboarding_gcp_token"])(
    "leaves a page whose address carries %s to the browser and never stores it",
    async (name) => {
      const page = `${ORIGIN}/auth/jwt/login?returnTo=%2Fdashboard&${name}=synthetic-code`;

      expect(await storedKeysFor(page)).toEqual({ stored: [], handled: false });
    },
  );
});
