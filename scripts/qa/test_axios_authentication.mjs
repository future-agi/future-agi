/**
 * Execute the unchanged Axios module in a VM, with real Axios and an in-memory
 * adapter. No frontend startup, browser, refresh endpoint, or network adapter.
 * Run: node --experimental-vm-modules scripts/qa/test_axios_authentication.mjs
 * Optional arguments: package.json beside the local installation (defaults to
 * frontend/package.json), then package.json beside a local Axios 1.5.1 install
 * for the byte-for-byte picker comparison.
 * Auth/storage and contract-validation boundaries are explicit test doubles.
 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { mock, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createContext, SourceTextModule, SyntheticModule } from "node:vm";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const require = createRequire(resolve(process.argv[2] || `${root}/frontend/package.json`));
const axios = require("axios");
const sourcePath = `${root}/frontend/src/utils/axios.js`;
const source = readFileSync(sourcePath, "utf8");
const sha = (value) => createHash("sha256").update(value).digest("hex");
const lock = readFileSync(`${root}/frontend/yarn.lock`, "utf8");
const manifest = JSON.parse(readFileSync(`${root}/frontend/package.json`, "utf8"));
const selector = `axios@${manifest.dependencies.axios}`;
const version = lock.split(/\r?\n\r?\n/).find((section) => {
  const header = section.split(/\r?\n/, 1)[0];
  return header.slice(0, -1).split(", ").some((key) => key.replace(/^"|"$/g, "") === selector);
})?.match(/^  version "([^"]+)"/m)?.[1];
assert.ok(version, `Missing Yarn lock entry for ${selector}`);
assert.equal(axios.VERSION, version);
const legacyAxios = process.argv[3] ? createRequire(resolve(process.argv[3]))("axios") : null;
if (legacyAxios) assert.equal(legacyAxios.VERSION, "1.5.1");

const access = "synthetic-access";
const rotated = "synthetic-rotated-access";
const originalHref = "http://offline.invalid/observe";
const plain = (value) => JSON.parse(JSON.stringify(value));
const unavailable = {
  status: false,
  type: "service_unavailable",
  code: "service_unavailable",
  detail: "Database temporarily unavailable.",
  message: "Database temporarily unavailable.",
  result: "Database temporarily unavailable.",
};
const denied = {
  status: false,
  type: "permission_error",
  code: "permission_denied",
  detail: "Access denied to this workspace",
};
const invalid = {
  status: false,
  type: "authentication_error",
  code: "authentication_failed",
  detail: "Access token expired",
};

async function fixture(replies, refresh = async () => ({ data: { access: rotated } })) {
  const queue = [];
  const queued = Promise.withResolvers();
  const storage = new Map();
  let refreshing = false;
  const auth = {
    addToQueue: mock.fn((entry) => {
      queue.push(entry);
      queued.resolve();
    }),
    clearTokens: mock.fn(),
    getIsRefreshing: mock.fn(() => refreshing),
    getRefreshToken: mock.fn(() => "synthetic-refresh"),
    getRememberMe: mock.fn(() => true),
    processQueue: mock.fn((error, token) => {
      for (const entry of queue.splice(0)) {
        if (error) entry.reject(error);
        else entry.resolve(token);
      }
    }),
    refreshTokenRequest: mock.fn(refresh),
    setIsRefreshing: mock.fn((value) => { refreshing = value; }),
    setSession: mock.fn(),
  };
  const resetUser = mock.fn();
  const window = {
    location: { href: originalHref, pathname: new URL(originalHref).pathname, replace: mock.fn() },
    dispatchEvent: mock.fn(),
  };
  const context = createContext({
    window,
    localStorage: { getItem: (key) => storage.get(key) ?? null },
    sessionStorage: {
      getItem: (key) => ({ organizationId: "fixture-org", workspaceId: "fixture-ws" })[key] ?? null,
      setItem: mock.fn(),
    },
    URLSearchParams,
  });
  const contracts = {
    assertContractedRequestConfig: mock.fn((value) => value),
    assertContractedResponse: mock.fn((value) => value),
    findOpenApiEndpoint: (path, method) =>
      method === "post" && path.split("?")[0] === "/tracer/dashboard/metrics/"
        ? { template: "/tracer/dashboard/metrics/", contract: { readQueryPost: true } }
        : null,
  };
  const imports = {
    axios: { default: axios, AxiosHeaders: axios.AxiosHeaders },
    notistack: { enqueueSnackbar: () => assert.fail("Unexpected snackbar path") },
    "src/auth/context/jwt/utils": auth,
    "src/config-global": { HOST_API: "http://offline.invalid" },
    "src/api/contracts/api-surface": { apiPath: (path) => path },
    "src/api/contracts/openapi-contract": contracts,
    "./Mixpanel": { resetUser },
    "./logger": { default: { debug() {}, warn() {} } },
  };
  const module = new SourceTextModule(source, { context, identifier: sourcePath });
  await module.link((specifier) => {
    if (["./constants", "./sessionKeys", "./retryAfter", "src/auth/context/jwt/refresh-error"].includes(specifier)) {
      const relative = specifier.startsWith("./") ? `src/utils/${specifier.slice(2)}` : specifier;
      const path = `${root}/frontend/${relative}.js`;
      return new SourceTextModule(readFileSync(path, "utf8"), { context, identifier: path });
    }
    assert.ok(Object.hasOwn(imports, specifier), "Unexpected application dependency");
    const values = imports[specifier];
    return new SyntheticModule(Object.keys(values), function () {
      for (const [key, value] of Object.entries(values)) this.setExport(key, value);
    }, { context });
  });
  await module.evaluate();
  const client = module.namespace.default;
  const requests = [];
  const adapter = async (config) => {
    // Every request/replay must stay on this adapter; replies are consumed once.
    assert.equal(config.adapter, adapter);
    const next = replies[requests.length];
    requests.push(config);
    assert.ok(next, "Unexpected additional request/retry");
    const response = { headers: {}, ...next, config };
    if (next.status >= 400) {
      throw new axios.AxiosError("Synthetic HTTP failure", next.status >= 500 ? "ERR_BAD_RESPONSE" : "ERR_BAD_REQUEST", config, undefined, response);
    }
    return response;
  };
  client.defaults.adapter = adapter;
  const send = (url = "/tracer/users/") => client.request({
    url,
    method: url === "/accounts/user-info/" ? "get" : "post",
    ...(url === "/accounts/user-info/" ? {} : { data: { project_id: "fixture-project" } }),
    headers: { Authorization: `Bearer ${access}`, "X-Organization-Id": "fixture-org", "X-Workspace-Id": "fixture-ws" },
  });
  return {
    client, send, requests, auth, resetUser, window, contracts, storage,
    queued: queued.promise, readQuery: module.namespace.readQuery,
  };
}

function assertUntouched(f) {
  for (const name of Object.keys(f.auth)) assert.equal(f.auth[name].mock.callCount(), 0, name);
  assert.equal(f.resetUser.mock.callCount(), 0);
  assert.equal(f.window.location.href, originalHref);
  assert.equal(f.requests.length, 1);
}

async function rejected(promise, body, statusCode, transportCode) {
  await assert.rejects(promise, (error) => {
    assert.deepEqual(plain(error), { ...body, statusCode, transportCode });
    return true;
  });
}

for (const url of ["/accounts/user-info/", "/tracer/users/", "/tracer/dashboard/metrics/"]) {
  await test(`503 rejects unchanged without refresh or token clearing: ${url}`, async () => {
    const f = await fixture([{ status: 503, data: unavailable }]);
    await rejected(f.send(url), unavailable, 503, "ERR_BAD_RESPONSE");
    assertUntouched(f);
    assert.equal(f.contracts.assertContractedResponse.mock.callCount(), 1);
  });
}

await test("401 refreshes once and real Axios replays exact body and scopes", async () => {
  const f = await fixture([{ status: 401, data: invalid }, { status: 200, data: { fixture: "replay" } }]);
  const response = await f.send();
  assert.equal(response.status, 200);
  assert.deepEqual(response.data, { fixture: "replay" });
  assert.equal(f.requests.length, 2);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 1);
  assert.equal(f.auth.setSession.mock.callCount(), 1);
  assert.ok(f.auth.setSession.mock.calls[0].arguments[0] === rotated, "Rotated credential handed to session helper");
  assert.equal(f.auth.setSession.mock.calls[0].arguments[1], "fixture-org");
  assert.deepEqual(f.auth.setIsRefreshing.mock.calls.map((c) => c.arguments[0]), [true, false]);
  assert.equal(f.auth.clearTokens.mock.callCount(), 0);
  assert.equal(f.resetUser.mock.callCount(), 0);
  assert.equal(f.window.location.href, originalHref);
  for (const r of f.requests) {
    assert.equal(r.url, "/tracer/users/");
    assert.equal(r.method, "post");
    assert.deepEqual(JSON.parse(r.data), { project_id: "fixture-project" });
    assert.equal(r.headers.get("X-Organization-Id"), "fixture-org");
    assert.equal(r.headers.get("X-Workspace-Id"), "fixture-ws");
  }
  assert.ok(f.requests[1].headers.get("Authorization") === `Bearer ${rotated}`, "Replay uses rotated credential");
  assert.equal(f.requests[1]._retry, true);
  assert.equal(f.client.defaults.headers.common["X-Workspace-Id"], "fixture-ws");
  assert.equal(f.client.defaults.headers.common["X-Organization-Id"], "fixture-org");
});

await test("401 then 503 replay remains an error, not success or another refresh", async () => {
  const f = await fixture([{ status: 401, data: invalid }, { status: 503, data: unavailable }]);
  await rejected(f.send(), unavailable, 503, "ERR_BAD_RESPONSE");
  assert.equal(f.requests.length, 2);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 1);
  assert.equal(f.auth.clearTokens.mock.callCount(), 0);
});

await test("401 then another 401 rejects with no refresh loop", async () => {
  const f = await fixture([{ status: 401, data: invalid }, { status: 401, data: invalid }]);
  await rejected(f.send(), invalid, 401, "ERR_BAD_REQUEST");
  assert.equal(f.requests.length, 2);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 1);
});

await test("refused refresh rejects without replay; existing cleanup is retained", async () => {
  const failure = Object.assign(new Error("Synthetic refresh refusal"), { statusCode: 401 });
  const f = await fixture([{ status: 401, data: invalid }], async () => { throw failure; });
  await assert.rejects(f.send(), (error) => error === failure);
  assert.equal(f.requests.length, 1);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 1);
  assert.equal(f.auth.clearTokens.mock.callCount(), 1);
  assert.equal(f.resetUser.mock.callCount(), 1);
  assert.equal(f.auth.setSession.mock.calls[0].arguments[0], null);
  assert.equal(f.window.location.href, "/auth/jwt/login");
});

for (const url of ["/tracer/users/", "/tracer/dashboard/metrics/"]) {
  await test(`nonauth 403 rejects without refresh or token clearing: ${url}`, async () => {
    const f = await fixture([{ status: 403, data: denied }]);
    await rejected(f.send(url), denied, 403, "ERR_BAD_REQUEST");
    assertUntouched(f);
  });
}

await test("auth-endpoint 403 does not refresh but retains existing logout behavior", async () => {
  const f = await fixture([{ status: 403, data: denied }]);
  await rejected(f.send("/accounts/user-info/"), denied, 403, "ERR_BAD_REQUEST");
  assert.equal(f.requests.length, 1);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 0);
  assert.equal(f.auth.clearTokens.mock.callCount(), 1);
  assert.equal(f.window.location.href, "/auth/jwt/login");
});

await test("the refresh endpoint's own 401 does not recursively refresh", async () => {
  const f = await fixture([{ status: 401, data: invalid }]);
  await rejected(f.send("/accounts/token/refresh/"), invalid, 401, "ERR_BAD_REQUEST");
  assertUntouched(f);
});

await test("transient refresh error rejects without replay or logout", async () => {
  const failure = new Error("Synthetic transport failure");
  const f = await fixture([{ status: 401, data: invalid }], async () => { throw failure; });
  await assert.rejects(f.send(), (error) => error === failure);
  assert.equal(f.requests.length, 1);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 1);
  assert.equal(f.auth.processQueue.mock.callCount(), 1);
  const [queuedError, queuedToken] = f.auth.processQueue.mock.calls[0].arguments;
  assert.equal(queuedError, failure);
  assert.equal(queuedToken, null);
  assert.equal(f.auth.setSession.mock.callCount(), 0);
  assert.equal(f.auth.clearTokens.mock.callCount(), 0);
  assert.equal(f.resetUser.mock.callCount(), 0);
  assert.equal(f.window.location.href, originalHref);
});

await test("a changed session generation discards the old refresh result", async () => {
  const f = await fixture([{ status: 401, data: invalid }], async () => {
    f.storage.set("fai_auth_generation", "replacement");
    return { data: { access: rotated } };
  });
  f.storage.set("fai_auth_generation", "original");
  await assert.rejects(f.send(), { message: "session replaced" });
  assert.equal(f.requests.length, 1);
  assert.equal(f.auth.setSession.mock.callCount(), 0);
  assert.equal(f.auth.clearTokens.mock.callCount(), 0);
  assert.equal(f.window.location.replace.mock.callCount(), 1);
  assert.equal(f.window.location.replace.mock.calls[0].arguments[0], "/dashboard/develop");
});

await test("concurrent 401s use a single refresh and replay both requests", { timeout: 5000 }, async () => {
  const refresh = Promise.withResolvers();
  const f = await fixture([
    { status: 401, data: invalid }, { status: 401, data: invalid },
    { status: 200, data: { ok: true } }, { status: 200, data: { ok: true } },
  ], () => refresh.promise);
  const responses = Promise.all([f.send(), f.send()]);
  await Promise.race([f.queued, responses.then(() => assert.fail("No request was queued"))]);
  assert.equal(f.auth.refreshTokenRequest.mock.callCount(), 1);
  assert.equal(f.requests.length, 2);
  refresh.resolve({ data: { access: rotated } });
  assert.deepEqual((await responses).map(({ status }) => status), [200, 200]);
  assert.equal(f.requests.length, 4);
  assert.equal(f.auth.addToQueue.mock.callCount(), 1);
  for (const req of f.requests.slice(2)) assert.equal(req.headers.get("Authorization"), `Bearer ${rotated}`);
});

await test("FormData upload reaches the adapter with its file intact", async () => {
  const f = await fixture([{ status: 200, data: { uploaded: true } }]);
  const form = new FormData();
  form.append("file", new Blob(["fixture contents"], { type: "text/plain" }), "fixture.txt");
  const response = await f.client.postForm("/model-hub/upload-file/", form);
  assert.deepEqual(response.data, { uploaded: true });
  assert.equal(f.requests.length, 1);
  assert.match(f.requests[0].headers.getContentType(), /^multipart\/form-data/);
  const uploaded = f.requests[0].data.get("file");
  assert.equal(uploaded.name, "fixture.txt");
  assert.equal(uploaded.type, "text/plain");
  assert.equal(await uploaded.text(), "fixture contents");
});

await test("blob response failures retain status and transport classification", async () => {
  const blob = new Blob([JSON.stringify(unavailable)], { type: "application/json" });
  const f = await fixture([{ status: 503, data: blob }]);
  await assert.rejects(f.client.get("/model-hub/exports/", { responseType: "blob" }), (error) => {
    assert.equal(error.statusCode, 503);
    assert.equal(error.transportCode, "ERR_BAD_RESPONSE");
    return true;
  });
  assert.equal(f.requests[0].responseType, "blob");
  assert.equal(f.contracts.assertContractedResponse.mock.calls[0].arguments[0].data, blob);
  assertUntouched(f);
});

await test("429 retains only the validated delta-seconds wait", async () => {
  const f = await fixture([{ status: 429, data: unavailable, headers: { "Retry-After": "7" } }]);
  await assert.rejects(f.send(), (error) => {
    assert.equal(error.statusCode, 429);
    assert.equal(error.retryAfterSeconds, 7);
    assert.equal(error.headers, undefined);
    return true;
  });
  assertUntouched(f);
});

await test("long picker requests retain the legacy URL at the exact fallback boundary", async () => {
  const url = "/tracer/dashboard/metrics/";
  const project_ids = Array.from({ length: 200 }, (_, i) => `project-${i}`);
  const prefix = `http://offline.invalid${url}?${project_ids.map((id) => `project_ids[]=${id}`).join("&")}&cursor=`;
  const suffix = "[a]+$, :é";
  const encodedSuffix = "[a]%2B$,+:%C3%A9";
  const padding = "x".repeat(8192 - prefix.length - encodedSuffix.length);
  const params = { project_ids, cursor: padding + suffix };
  const f = await fixture([{ status: 405, data: { message: "POST unavailable" } }, { status: 200, data: { ok: true } }]);
  await f.readQuery(url, { params });
  assert.deepEqual(f.requests.map((r) => r.method), ["post", "get"]);
  const actual = f.client.getUri(f.requests[1]);
  assert.equal(actual.length, 8192);
  assert.equal(actual, prefix + padding + encodedSuffix);
  if (legacyAxios) {
    const reference = legacyAxios.getUri({ baseURL: "http://offline.invalid", url, params });
    assert.equal(actual, reference);
    console.log(JSON.stringify({ pickerUrlBytes: Buffer.byteLength(actual), projectIds: project_ids.length, reference: legacyAxios.VERSION, actual: axios.VERSION, equal: true, sha256: sha(actual) }));
  }

  const over = await fixture([{ status: 405, data: { message: "POST unavailable" } }]);
  await assert.rejects(over.readQuery(url, { params: { ...params, cursor: `${params.cursor}x` } }), /too large for legacy GET/);
  assert.deepEqual(over.requests.map((r) => r.method), ["post"]);
});

console.log(JSON.stringify({ axios: axios.VERSION, sourceSHA256: sha(source), network: "in-memory adapter only", scope: "actual interceptor; auth/storage/contracts mocked" }));
