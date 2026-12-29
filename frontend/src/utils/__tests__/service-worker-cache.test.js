import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";

const source = readFileSync("public/service-worker.js", "utf8");
const ORIGIN = "https://app.example.com";

// Run the shipped worker with its globals stubbed and return a way to drive "fetch".
// `failures`: how many requests fail before one goes through; true when all of them do.
function loadWorker({ cacheControl = "", failures = 0, onLine = true } = {}) {
  const listeners = {};
  const stored = new Map();
  const deleted = [];
  const pauses = [];
  let asked = 0;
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
      return Object.assign(makeResponse(body, init), {
        type: init?.headers?.["Content-Type"],
      });
    },
    setTimeout(done, ms) {
      pauses.push(ms);
      done();
    },
    fetch: async () => {
      asked += 1;
      if (failures === true || asked <= failures) throw new Error("offline");
      return makeResponse("network");
    },
    self: {
      location: { origin: ORIGIN },
      navigator: { onLine },
      skipWaiting() {},
      clients: { claim: () => Promise.resolve() },
      addEventListener(type, listener) {
        listeners[type] = listener;
      },
    },
  });
  async function get(path, request = {}) {
    let responded;
    listeners.fetch({
      request: { method: "GET", url: `${ORIGIN}${path}`, ...request },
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
  return { get, activate, stored, deleted, pauses, asked: () => asked };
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
    await sw.get("/omega/studio/index.js");
    await sw.get("/omega/console/index.js");
    await sw.get("/omega");
    expect(sw.stored.size).toBe(0);
  });

  it("leaves GET requests under /omega/api/ to the browser while still handling other same-origin GETs", async () => {
    const sw = loadWorker();
    expect(await sw.get("/omega/api")).toBeUndefined();
    expect(await sw.get("/omega/api/healthz")).toBeUndefined();
    expect(await sw.get("/omega/api/workspace/deployments")).toBeUndefined();
    expect(sw.asked()).toBe(0);
    expect((await sw.get("/dashboard")).body).toBe("network");
    expect(sw.asked()).toBe(1);
  });

  it("respects no-store and private responses", async () => {
    for (const cacheControl of [
      "no-store",
      "private, max-age=0",
      "max-age=60, No-Store",
    ]) {
      const sw = loadWorker({ cacheControl });
      await sw.get("/dashboard");
      expect(sw.stored.size).toBe(0);
    }
    const sw = loadWorker({
      cacheControl: "public, max-age=31536000, immutable",
    });
    await sw.get("/assets/index-abc123.js");
    expect(sw.stored.size).toBe(1);
  });

  it("deletes caches from earlier versions on activate", async () => {
    const sw = loadWorker();
    await sw.activate();
    expect(sw.deleted).toEqual(["futureagi-v2"]);
  });

  it("still answers from the cache when the network is down", async () => {
    const sw = loadWorker({ failures: true });
    sw.stored.set(`${ORIGIN}/dashboard`, { body: "cached" });
    expect((await sw.get("/dashboard")).body).toBe("cached");
    expect((await sw.get("/other")).status).toBe(503);
  });
});

describe("service worker while the network changes", () => {
  it.each(["/dashboard", "/assets/index-abc123.js", "/assets/logo.svg"])(
    "sends %s once more after a pause",
    async (path) => {
      const sw = loadWorker({ failures: 1 });
      expect((await sw.get(path)).body).toBe("network");
      expect(sw.asked()).toBe(2);
      expect(sw.pauses).toHaveLength(1);
      expect(sw.pauses[0]).toBeGreaterThanOrEqual(500);
    },
  );

  it("sends a request that is answered only once, also when the answer is an error", async () => {
    const sw = loadWorker();
    await sw.get("/dashboard");
    expect(sw.asked()).toBe(1);
  });

  it("does not wait without any network, or for a page that nobody waits for", async () => {
    const offline = loadWorker({ failures: true, onLine: false });
    offline.stored.set(`${ORIGIN}/dashboard`, { body: "cached" });
    expect((await offline.get("/dashboard")).body).toBe("cached");
    expect(offline.asked()).toBe(1);
    const left = loadWorker({ failures: true });
    await left.get("/dashboard", { signal: { aborted: true } });
    expect(left.asked()).toBe(1);
  });

  it("answers a page that did not load with what happened and a way to try again", async () => {
    const sw = loadWorker({ failures: true });
    const page = await sw.get("/dashboard/hub", { mode: "navigate" });
    expect(page.status).toBe(503);
    expect(page.type).toBe("text/html; charset=utf-8");
    const shown = new DOMParser().parseFromString(page.body, "text/html");
    expect(shown.querySelector("h1").textContent).toBe(
      "This page did not load",
    );
    expect(shown.querySelector("button").textContent).toBe("Try again");
    expect(sw.stored.size).toBe(0);
    // A script or a picture is no page.
    expect((await sw.get("/assets/index-abc123.js")).body).toBe("Offline");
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
