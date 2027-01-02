// The Console-origin listener.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import {
  consolePolicies,
  CSP_REPORT_PATH,
  LEGACY_CSP_REPORT_PATH,
  previewDocumentPolicy,
  resolveStaticFile,
} from "../src/console-origin.mjs";
import { loadConfig } from "../src/policy.mjs";
import {
  fixtureManifest,
  fixturePolicy,
  mintAssertion,
  startGateway,
  writeJwks,
} from "./helpers.mjs";

const FA = "http://localhost:3031";
const CONSOLE = "http://127.0.0.1:3032";

function consoleBuild(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "omega-console-build-"));
  const outside = fs.mkdtempSync(
    path.join(os.tmpdir(), "omega-console-outside-"),
  );
  t.after(() => {
    fs.rmSync(root, { recursive: true, force: true });
    fs.rmSync(outside, { recursive: true, force: true });
  });
  // Match edge-console.Dockerfile: the fallback document is at the root, while the
  // built Console (OMEGA_CONSOLE_BASE=/omega/console/) is mounted below that prefix.
  const consoleDir = path.join(root, "omega", "console");
  fs.mkdirSync(path.join(consoleDir, "assets"), { recursive: true });
  const document =
    "<!doctype html><title>Console</title><script type=module src=/omega/console/assets/app-Ab12Cd34.js></script>";
  fs.writeFileSync(path.join(root, "index.html"), document);
  fs.writeFileSync(path.join(consoleDir, "console.html"), document);
  fs.writeFileSync(
    path.join(consoleDir, "assets", "app-Ab12Cd34.js"),
    "console.log(1)",
  );
  fs.writeFileSync(
    path.join(consoleDir, "assets", "naïve plan.txt"),
    "encoded asset",
  );
  fs.writeFileSync(
    path.join(consoleDir, "assets", "100% ready.txt"),
    "encoded asset",
  );
  fs.writeFileSync(
    path.join(root, "robots.txt"),
    "User-agent: *\nDisallow: /\n",
  );
  // A dotfile that EXISTS in the build and a real asset subdirectory must
  // still 404 (never served, never the SPA document).
  fs.writeFileSync(path.join(consoleDir, ".env"), "NOT_A_SECRET=fixture\n");
  fs.mkdirSync(path.join(consoleDir, ".well-known"), { recursive: true });
  fs.writeFileSync(
    path.join(consoleDir, ".well-known", "probe.txt"),
    "dot dir",
  );
  // The real hosted Console build ships one dot-leading file: Vite writes .vite/manifest.json
  // when the base is not "/" (read only from disk at build time, never by the browser).
  fs.mkdirSync(path.join(consoleDir, ".vite"), { recursive: true });
  fs.writeFileSync(path.join(consoleDir, ".vite", "manifest.json"), "{}");
  fs.mkdirSync(path.join(consoleDir, "assets", "nested"), { recursive: true });
  fs.writeFileSync(path.join(consoleDir, "assets", "nested", "x.js"), "1");
  fs.writeFileSync(path.join(outside, "secret.txt"), "outside the build");
  fs.symlinkSync(
    path.join(outside, "secret.txt"),
    path.join(consoleDir, "leak.txt"),
  );
  return root;
}

async function consoleGateway(t, gatewayOptions = {}) {
  const config = loadConfig({
    OMEGA_GATEWAY_MODE: "local",
    OMEGA_REMOTE_BASE_URL: "http://127.0.0.1:4318",
    OMEGA_SESSION_EXCHANGE_URL:
      "http://127.0.0.1:8000/accounts/omega/session-exchange/",
    OMEGA_ALLOWED_ORIGINS: FA,
    OMEGA_GATEWAY_BASE_PATH: "/omega/api",
    OMEGA_ASSERTION_JWKS_FILE: writeJwks(t),
    OMEGA_CONSOLE_ORIGIN: CONSOLE,
    OMEGA_CONSOLE_STATIC_DIR: consoleBuild(t),
  });
  const lines = [];
  const started = await startGateway(t, {
    ...gatewayOptions,
    config,
    log: (line) => lines.push(line),
  });
  return { ...started, lines, staticDir: config.consoleOrigin.staticDir };
}

test("Console documents carry the strict CSP framed only by Future AGI, and the security headers", async (t) => {
  const { consoleBase } = await consoleGateway(t);
  for (const route of [
    "/omega/console",
    "/omega/console/",
    "/omega/console/x-fixture-items/item-a",
    "/omega/console/console.html",
  ]) {
    const response = await fetch(`${consoleBase}${route}`, {
      headers: { accept: "text/html" },
    });
    assert.equal(response.status, 200, route);
    assert.match(await response.text(), /<title>Console<\/title>/);
    const csp = response.headers.get("content-security-policy");
    for (const directive of [
      "default-src 'self'",
      "script-src 'self' https://js.stripe.com https://*.js.stripe.com",
      "frame-src 'self' https://js.stripe.com https://hooks.stripe.com",
      "object-src 'none'",
      "base-uri 'none'",
      `frame-ancestors ${FA}`,
      "connect-src 'self' https://api.stripe.com",
      `report-uri ${CSP_REPORT_PATH}`,
    ]) {
      assert.ok(
        csp.split("; ").includes(directive),
        `${route}: ${directive} missing from ${csp}`,
      );
    }
    assert.doesNotMatch(
      csp.replaceAll("https://*.js.stripe.com", ""),
      /unsafe-inline|unsafe-eval|\*/,
    );
    assert.equal(
      response.headers.get("permissions-policy"),
      'camera=(), microphone=(), geolocation=(), payment=(self "https://js.stripe.com"), usb=(), interest-cohort=()',
    );
    assert.equal(
      response.headers.get("content-security-policy-report-only"),
      `require-trusted-types-for 'script'; report-uri ${CSP_REPORT_PATH}`,
    );
    assert.equal(response.headers.get("x-content-type-options"), "nosniff");
    assert.equal(response.headers.get("referrer-policy"), "no-referrer");
    assert.equal(response.headers.get("cache-control"), "no-cache");
    assert.equal(response.headers.get("access-control-allow-origin"), null);
  }
  const asset = await fetch(
    `${consoleBase}/omega/console/assets/app-Ab12Cd34.js`,
  );
  assert.equal(asset.status, 200);
  assert.equal(
    asset.headers.get("content-type"),
    "text/javascript; charset=utf-8",
  );
  assert.equal(
    asset.headers.get("cache-control"),
    "public, max-age=31536000, immutable",
  );
  assert.equal(await asset.text(), "console.log(1)");
  assert.equal(
    (await fetch(`${consoleBase}/omega/console/assets/missing.js`)).status,
    404,
  );
});

test("only the preview document of the build has the rules of a page an agent made, and the Console may frame it", async (t) => {
  const { consoleBase, staticDir } = await consoleGateway(t);
  const ask = (route, method = "GET") =>
    fetch(`${consoleBase}${route}`, { method, headers: { accept: "text/html" } });
  const rules = (response) =>
    response.headers.get("content-security-policy").split("; ");
  const address = "/omega/console/sealed-page.html";

  // A build without the file is answered with the Console, which keeps the Console's rules.
  const without = await ask(address);
  assert.match(await without.text(), /<title>Console<\/title>/);
  assert.ok(rules(without).includes("style-src 'self'"));
  assert.ok(rules(without).includes(`frame-ancestors ${FA}`));

  fs.writeFileSync(
    path.join(staticDir, "omega", "console", "sealed-page.html"),
    "<!doctype html><title>Preview</title>",
  );
  for (const method of ["GET", "HEAD"]) {
    const response = await ask(address, method);
    assert.equal(response.status, 200, method);
    assert.equal(
      response.headers.get("content-type"),
      "text/html; charset=utf-8",
    );
    assert.equal(
      response.headers.get("content-security-policy-report-only"),
      null,
    );
    assert.equal(response.headers.get("x-content-type-options"), "nosniff");
    assert.equal(response.headers.get("referrer-policy"), "no-referrer");
    assert.equal(response.headers.get("cache-control"), "no-cache");
    const policy = new Map(
      rules(response).map((rule) => {
        const [name, ...values] = rule.split(" ");
        return [name, values.join(" ")];
      }),
    );
    assert.equal(policy.get("frame-ancestors"), `'self' ${FA}`);
    assert.equal(
      policy.get("sandbox"),
      "allow-scripts allow-forms allow-modals",
    );
    // What a page brings with it may show; nothing in it names an address, and no request reports.
    for (const [name, value] of policy) {
      if (name === "frame-ancestors" || name === "sandbox") continue;
      for (const source of value.split(" "))
        assert.ok(
          ["'none'", "'unsafe-inline'", "data:", "blob:"].includes(source),
          `${name} ${source}`,
        );
    }
    for (const name of [
      "default-src",
      "connect-src",
      "frame-src",
      "child-src",
      "worker-src",
      "object-src",
      "base-uri",
      "form-action",
    ])
      assert.equal(policy.get(name), "'none'", name);
  }
  // Every other document of the build is as strict as before.
  for (const route of [
    "/omega/console/",
    "/omega/console/console.html",
    "/omega/console/chat/sealed-page.html",
    "/omega/console/sealed-page",
  ]) {
    const response = await ask(route);
    assert.match(await response.text(), /<title>Console<\/title>/, route);
    assert.ok(
      rules(response).includes(
        "script-src 'self' https://js.stripe.com https://*.js.stripe.com",
      ),
      route,
    );
    assert.ok(rules(response).includes("style-src 'self'"), route);
    assert.ok(rules(response).includes(`frame-ancestors ${FA}`), route);
  }
  assert.doesNotMatch(
    previewDocumentPolicy({ frameAncestors: [FA] }),
    /allow-same-origin|allow-top-navigation|allow-popups|allow-downloads|report-uri/,
  );
});

/** Keep dot segments and encodings intact; fetch would normalize some before sending. */
function rawRequest(base, method, target, accept = "*/*") {
  return new Promise((resolve, reject) => {
    const request = http.request(
      base,
      { method, path: target, headers: { accept } },
      (response) => {
        const chunks = [];
        response.on("error", reject);
        response.on("data", (chunk) => chunks.push(chunk));
        response.on("end", () =>
          resolve({
            status: response.statusCode,
            headers: response.headers,
            body: Buffer.concat(chunks).toString("utf8"),
          }),
        );
      },
    );
    request.on("error", reject);
    request.end();
  });
}

const absentStaticPaths = [
  "/",
  "/omega",
  "/omega/",
  "/omega/foo",
  "/omega/foo/nested",
  "/x-fixture-items/item-a",
  "/omega/consolex",
  "/omega/consolex/x-fixture-items",
  "/omega/console-old",
  "/omega/console.html",
  "/omega/api-ish",
  "/omega/apix",
  "/omega/apix/workspace/x-fixture/alpha",
  "/omega/api.json",
  "/omega/api%2fworkspace/x-fixture/alpha",
  "/omega/%61pi/workspace/x-fixture/alpha",
  "/index.html",
  "/robots.txt",
  "/assets/missing.js",
  "/omega/foo?view=x-fixture-items",
];
const malformedStaticPaths = [
  "/omega/console/.",
  "/omega/console/..",
  "/omega/console/../foo",
  "/omega/console/../../index.html",
  "/omega/console/x-fixture-items/../console.html",
  "/omega/console/./x-fixture-items",
  "/omega/./console/x-fixture-items",
  "/omega/foo/../console/x-fixture-items",
  "/omega/console/%2e/x-fixture-items",
  "/omega/console/%2e%2e/foo",
  "/omega/console/.%2E/foo",
  "/omega/console/%2e./foo",
  "/omega/console/assets/..%2f..%2findex.html",
  "/omega/console/%2F..%2F..%2Findex.html",
  "/omega/console/assets%5c..%5cindex.html",
  "/omega/console/x-fixture-items\\..\\console.html",
  "/omega/console/%252e%252e%252ffoo",
  "/omega/console/%25252e%25252e%25252ffoo",
  "/omega/console%2fx-fixture-items",
  "/omega%2fconsole/x-fixture-items",
  "/omega/%63onsole/x-fixture-items",
  "/omega/console/%00",
  "/omega/console/%E0%A4%A",
  "/omega/console/%",
  "//omega/console/x-fixture-items",
  "/omega//console/x-fixture-items",
  "/omega/console//x-fixture-items",
];

// Dotfiles and the asset root are files-only.
// No path segment starting with "." is ever served or answered with the document, and a
// directory or missing file at or below /omega/console/assets is a 404, never the SPA.
const filesOnlyStaticPaths = [
  "/omega/console/.env",
  "/omega/console/.env.local",
  "/omega/console/.git/config",
  "/omega/console/.well-known/probe.txt",
  "/omega/console/.well-known/",
  "/omega/console/.vite/manifest.json",
  "/omega/console/x-fixture-items/.hidden",
  "/omega/console/assets/.env",
  "/omega/console/%2Eenv",
  "/omega/console/assets",
  "/omega/console/assets/",
  "/omega/console/assets/nested",
  "/omega/console/assets/nested/",
  "/omega/console/assets/no-extension",
  "/omega/console/assets/missing.js",
  // Encoded spellings of the same targets (unreserved-character escapes are otherwise allowed).
  "/omega/console/%61ssets",
  "/omega/console/%61ssets/",
  "/omega/console/%61ssets/nested/",
  "/omega/console/assets/%2Eenv",
  "/omega/console/%2E%67it/config",
];

for (const method of ["GET", "HEAD"]) {
  for (const [kind, routes] of [
    ["outside /omega/console", absentStaticPaths],
    ["with traversal or ambiguous encodings", malformedStaticPaths],
    ["for dotfiles or the files-only asset root", filesOnlyStaticPaths],
  ]) {
    test(`Console ${method} requests ${kind} return 404, never the SPA`, async (t) => {
      const { consoleBase, calls } = await consoleGateway(t);
      const failures = [];
      for (const route of routes) {
        for (const accept of ["*/*", "text/html"]) {
          const response = await rawRequest(consoleBase, method, route, accept);
          if (response.status !== 404)
            failures.push({ route, accept, status: response.status });
          else {
            assert.equal(
              response.headers["content-type"],
              "application/json; charset=utf-8",
              route,
            );
            assert.equal(response.headers["cache-control"], "no-store", route);
            assert.equal(
              response.headers["x-content-type-options"],
              "nosniff",
              route,
            );
            if (method === "HEAD") assert.equal(response.body, "", route);
            else {
              // The listener's one 404 contract: exactly {error, requestId}; requestId is the
              // per-request trace id (never a file body, a listing or build information).
              const body = JSON.parse(response.body);
              assert.deepEqual(
                Object.keys(body).sort(),
                ["error", "requestId"],
                route,
              );
              assert.equal(body.error, "not_found", route);
              assert.match(body.requestId, /^[0-9a-f]{32}$/, route);
            }
          }
        }
      }
      assert.deepEqual(calls.exchange, []);
      assert.deepEqual(calls.upstream, []);
      assert.deepEqual(
        failures,
        [],
        "out-of-scope and malformed targets must not serve static content",
      );
    });
  }

  test(`Console ${method} client routes still load the root index under /omega/console`, async (t) => {
    const { consoleBase, gateway } = await consoleGateway(t);
    const document = fs.readFileSync(
      path.join(gateway.config.consoleOrigin.staticDir, "index.html"),
      "utf8",
    );
    for (const route of [
      "/omega/console",
      "/omega/console/",
      "/omega/console/x-fixture-items/item-a",
      "/omega/console/x-fixture-items/item-a/parts?view=recent",
    ]) {
      for (const accept of ["*/*", "text/html"]) {
        const response = await rawRequest(consoleBase, method, route, accept);
        assert.equal(response.status, 200, route);
        assert.equal(
          response.headers["content-type"],
          "text/html; charset=utf-8",
          route,
        );
        assert.equal(
          response.headers["content-length"],
          String(Buffer.byteLength(document)),
          route,
        );
        assert.equal(response.headers["cache-control"], "no-cache", route);
        assert.match(
          response.headers["content-security-policy"],
          /default-src 'self'/,
          route,
        );
        assert.equal(response.body, method === "HEAD" ? "" : document, route);
      }
    }
    // An explicit document request may include dots in a client route.
    const dotted = await rawRequest(
      consoleBase,
      method,
      "/omega/console/x-fixture-items/item.v2",
      "text/html",
    );
    assert.equal(dotted.status, 200);
    assert.equal(dotted.body, method === "HEAD" ? "" : document);
  });

  test(`Console ${method} assets keep their bytes, cache headers and missing-file 404s`, async (t) => {
    const { consoleBase } = await consoleGateway(t);
    // Safe filename encodings must keep working, including unreserved characters.
    for (const route of [
      "/omega/console/assets/app-Ab12Cd34.js",
      "/omega/console/assets/%61pp-Ab12Cd34%2Ejs",
    ]) {
      const asset = await rawRequest(consoleBase, method, route);
      assert.equal(asset.status, 200, route);
      assert.equal(
        asset.headers["content-type"],
        "text/javascript; charset=utf-8",
      );
      assert.equal(
        asset.headers["content-length"],
        String(Buffer.byteLength("console.log(1)")),
      );
      assert.equal(
        asset.headers["cache-control"],
        "public, max-age=31536000, immutable",
      );
      assert.equal(asset.headers["content-security-policy"], undefined);
      assert.equal(asset.body, method === "HEAD" ? "" : "console.log(1)");
    }
    for (const route of [
      "/omega/console/assets/na%C3%AFve%20plan.txt",
      "/omega/console/assets/100%25%20ready.txt",
    ]) {
      const encoded = await rawRequest(consoleBase, method, route);
      assert.equal(encoded.status, 200, route);
      assert.equal(encoded.headers["cache-control"], "no-cache");
      assert.equal(encoded.body, method === "HEAD" ? "" : "encoded asset");
    }
    for (const route of [
      "/omega/console/assets/missing.js",
      "/omega/console/leak.txt",
    ]) {
      assert.equal(
        (await rawRequest(consoleBase, method, route)).status,
        404,
        route,
      );
    }
    const api = await rawRequest(
      consoleBase,
      method,
      "/omega/api",
      "text/html",
    );
    assert.equal(
      api.status,
      403,
      "the API root is routed to the API wall, never to static fallback",
    );
    assert.equal(
      api.headers["content-type"],
      "application/json; charset=utf-8",
    );
  });
}

test("Trusted Types move into the enforced policy when asked", () => {
  const policies = consolePolicies(
    { frameAncestors: [FA] },
    { trustedTypes: "enforce" },
  );
  assert.match(policies.enforced, /require-trusted-types-for 'script'/);
  assert.equal(policies.reportOnly, null);
});

test("Console CSP and Permissions-Policy allow only pinned Stripe Elements origins", () => {
  const policies = consolePolicies({ frameAncestors: [FA] });
  const directives = new Map(
    policies.enforced.split("; ").map((entry) => {
      const [name, ...rest] = entry.split(" ");
      return [name, rest];
    }),
  );
  assert.deepEqual(directives.get("script-src"), [
    "'self'",
    "https://js.stripe.com",
    "https://*.js.stripe.com",
  ]);
  assert.deepEqual(directives.get("frame-src"), [
    "'self'",
    "https://js.stripe.com",
    "https://hooks.stripe.com",
  ]);
  assert.deepEqual(directives.get("connect-src"), [
    "'self'",
    "https://api.stripe.com",
  ]);
  assert.deepEqual(directives.get("object-src"), ["'none'"]);
  assert.deepEqual(directives.get("form-action"), ["'none'"]);
});

test("static paths cannot leave the build: traversal, encoded dots and symlinks are refused", async (t) => {
  const { consoleBase } = await consoleGateway(t);
  for (const route of [
    "/../../etc/passwd",
    "/%2e%2e/%2e%2e/etc/passwd",
    "/omega/console/leak.txt",
    "/omega/console/assets/..%2f..%2fleak.txt",
    "/%00",
  ]) {
    const response = await fetch(`${consoleBase}${route}`);
    const text = await response.text();
    assert.equal(text.includes("outside the build"), false, route);
    assert.equal(text.includes("root:"), false, route);
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "omega-console-resolve-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  fs.writeFileSync(path.join(root, "index.html"), "x");
  assert.equal(resolveStaticFile(root, "/../index.html"), null);
  assert.equal(resolveStaticFile(root, "/a%5C..%5Cindex.html"), null);
  assert.equal(resolveStaticFile(root, "/%E0%A4%A"), null);
  assert.ok(resolveStaticFile(root, "/"));
});

test("the Console-origin API accepts pre-minted assertions only, never a Future AGI token", async (t) => {
  const { consoleBase, calls } = await consoleGateway(t);
  const browser = await fetch(
    `${consoleBase}/omega/api/workspace/x-fixture/alpha`,
    { headers: { authorization: "Bearer fi-browser-token" } },
  );
  assert.equal(browser.status, 401);
  assert.equal((await browser.json()).error, "omega_assertion_required");
  assert.equal(browser.headers.get("x-content-type-options"), "nosniff");
  assert.equal(
    calls.exchange.length,
    0,
    "a browser token never reaches the issuer from this origin",
  );
  const assertion = mintAssertion({ iss: "https://host.example.test/omega" });
  const ok = await fetch(`${consoleBase}/omega/api/workspace/x-fixture/alpha`, {
    headers: { authorization: `Bearer ${assertion}`, origin: CONSOLE },
  });
  // EE is not running in this test: the call reaches the stub upstream through the harness.
  assert.equal(ok.status, 200);
  assert.equal(calls.upstream.length, 1);
  assert.equal(
    calls.upstream[0].init.headers.authorization,
    `Bearer ${assertion}`,
  );
  const foreign = await fetch(
    `${consoleBase}/omega/api/workspace/x-fixture/alpha`,
    {
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        origin: "https://evil.example",
      },
    },
  );
  assert.equal(foreign.status, 403);
  assert.equal((await foreign.json()).error, "origin_not_allowed");
  const faOrigin = await fetch(
    `${consoleBase}/omega/api/workspace/x-fixture/alpha`,
    { headers: { authorization: `Bearer ${mintAssertion()}`, origin: FA } },
  );
  assert.equal(
    faOrigin.status,
    403,
    "the Future AGI origin does not call the Console origin's API",
  );
  const eeOnly = await fetch(`${consoleBase}/omega/api/x-fixture-ee/gamma`, {
    headers: { authorization: `Bearer ${mintAssertion({ role: "owner" })}` },
  });
  assert.equal(eeOnly.status, 403);
  assert.equal(calls.upstream.length, 1);
});

test("the app listener keeps serving the tabs with browser tokens while the Console listener runs", async (t) => {
  const tabPath = "/workspace/x-fixture/tab-items";
  const routePolicy = fixturePolicy((source) => {
    source.products.routes.push({ prefix: tabPath, product: "sandboxes" });
    return source;
  });
  const manifest = fixtureManifest((source) => {
    source.routes.push({
      method: "GET",
      path: tabPath,
      role: "member",
      body: "none",
      timeout: "read",
      rate: "read",
    });
    return source;
  }, routePolicy);
  const { base, calls } = await consoleGateway(t, { manifest, routePolicy });
  const response = await fetch(`${base}/omega/api${tabPath}`, {
    headers: { authorization: "Bearer fi-browser-token", origin: FA },
  });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("access-control-allow-origin"), FA);
  assert.equal(calls.exchange.length, 1);
  // The app listener serves no Console files or SPA fallback, on either method.
  for (const method of ["GET", "HEAD"]) {
    for (const route of [
      "/",
      "/omega",
      "/omega/foo",
      "/omega/console",
      "/omega/console/x-fixture-items/item-a",
      "/omega/console/assets/app-Ab12Cd34.js",
      "/index.html",
    ]) {
      assert.equal(
        (await rawRequest(base, method, route, "text/html")).status,
        404,
        `${method} ${route}`,
      );
    }
  }
});

test("CSP reports are accepted, reduced to directive and blocked origin, and logged", async (t) => {
  const { consoleBase, lines } = await consoleGateway(t);
  const response = await fetch(`${consoleBase}${CSP_REPORT_PATH}`, {
    method: "POST",
    headers: { "content-type": "application/csp-report" },
    body: JSON.stringify({
      "csp-report": {
        "violated-directive": "script-src-elem",
        "blocked-uri": "https://evil.example/x.js?token=abc",
        "document-uri": `${CONSOLE}/x-fixture-items/private-fixture-item`,
      },
    }),
  });
  assert.equal(response.status, 204);
  await new Promise((resolve) => setTimeout(resolve, 20));
  const line = lines.find((record) => record.route === CSP_REPORT_PATH);
  assert.equal(line.reason, "csp:script-src-elem:https://evil.example:enforce");
  assert.equal(JSON.stringify(lines).includes("private-fixture-item"), false);
  assert.equal(JSON.stringify(lines).includes("token=abc"), false);
  const oversized = await fetch(`${consoleBase}${CSP_REPORT_PATH}`, {
    method: "POST",
    body: "x".repeat(20_000),
  });
  assert.equal(oversized.status, 204);
});

test("CSP report sink is routed under /omega/console and keeps the legacy root path working", async (t) => {
  assert.equal(CSP_REPORT_PATH, "/omega/console/__omega/csp-report");
  assert.equal(LEGACY_CSP_REPORT_PATH, "/__omega/csp-report");
  const { base, consoleBase, lines } = await consoleGateway(t);

  const doc = await fetch(`${consoleBase}/omega/console/`, {
    headers: { accept: "text/html" },
  });
  assert.equal(doc.status, 200);
  assert.ok(
    doc.headers
      .get("content-security-policy")
      ?.split("; ")
      .includes("report-uri /omega/console/__omega/csp-report"),
  );
  assert.equal(
    doc.headers.get("content-security-policy-report-only"),
    "require-trusted-types-for 'script'; report-uri /omega/console/__omega/csp-report",
  );

  for (const [index, reportPath] of [
    CSP_REPORT_PATH,
    LEGACY_CSP_REPORT_PATH,
  ].entries()) {
    const response = await fetch(`${consoleBase}${reportPath}`, {
      method: "POST",
      headers: { "content-type": "application/csp-report" },
      body: JSON.stringify({
        "csp-report": {
          "violated-directive": `script-src-${index}`,
          "blocked-uri": `https://blocked-${index}.example/app.js?secret=1`,
        },
      }),
    });
    assert.equal(response.status, 204, reportPath);
    // Non-POST requests to the report sink must never fall back to the SPA document.
    for (const method of ["GET", "HEAD"]) {
      const nonPost = await rawRequest(consoleBase, method, reportPath, "text/html");
      assert.equal(nonPost.status, 404, `${method} ${reportPath}`);
    }
    // App listener never exposes the Console CSP report sink.
    const onApp = await fetch(`${base}${reportPath}`, {
      method: "POST",
      headers: { "content-type": "application/csp-report" },
      body: "{}",
    });
    assert.equal(onApp.status, 404, `app POST ${reportPath}`);
  }

  await new Promise((resolve) => setTimeout(resolve, 20));
  const reasons = lines
    .filter((record) => record.route === CSP_REPORT_PATH)
    .map((record) => record.reason);
  assert.ok(reasons.includes("csp:script-src-0:https://blocked-0.example:enforce"));
  assert.ok(reasons.includes("csp:script-src-1:https://blocked-1.example:enforce"));
});

test("flat dist-embed build serves /omega/console/ via console.html and resolves /omega/console/assets/*", async (t) => {
  const flatRoot = fs.mkdtempSync(path.join(os.tmpdir(), "omega-console-flat-"));
  t.after(() => fs.rmSync(flatRoot, { recursive: true, force: true }));
  fs.mkdirSync(path.join(flatRoot, "assets"), { recursive: true });
  fs.writeFileSync(
    path.join(flatRoot, "index.html"),
    "<!doctype html><title>Legacy Redirect</title>",
  );
  fs.writeFileSync(
    path.join(flatRoot, "console.html"),
    "<!doctype html><title>Embedded Console</title><script type=module src=/omega/console/assets/entry-Ab12Cd34.js></script>",
  );
  fs.writeFileSync(
    path.join(flatRoot, "assets", "entry-Ab12Cd34.js"),
    "console.log('embed')",
  );
  fs.writeFileSync(path.join(flatRoot, ".env"), "SECRET=never\n");

  const config = loadConfig({
    OMEGA_GATEWAY_MODE: "local",
    OMEGA_REMOTE_BASE_URL: "http://127.0.0.1:4318",
    OMEGA_SESSION_EXCHANGE_URL:
      "http://127.0.0.1:8000/accounts/omega/session-exchange/",
    OMEGA_ALLOWED_ORIGINS: FA,
    OMEGA_GATEWAY_BASE_PATH: "/omega/api",
    OMEGA_ASSERTION_JWKS_FILE: writeJwks(t),
    OMEGA_CONSOLE_ORIGIN: CONSOLE,
    OMEGA_CONSOLE_STATIC_DIR: flatRoot,
  });
  const { consoleBase } = await startGateway(t, { config });

  for (const route of ["/omega/console", "/omega/console/", "/omega/console/agents"]) {
    const res = await fetch(`${consoleBase}${route}`, {
      headers: { accept: "text/html" },
    });
    assert.equal(res.status, 200, route);
    const body = await res.text();
    assert.match(body, /<title>Embedded Console<\/title>/);
    assert.doesNotMatch(body, /Legacy Redirect/);
    assert.ok(res.headers.get("content-security-policy")?.includes(`frame-ancestors ${FA}`));
  }

  const asset = await fetch(`${consoleBase}/omega/console/assets/entry-Ab12Cd34.js`);
  assert.equal(asset.status, 200);
  assert.equal(await asset.text(), "console.log('embed')");
  assert.equal(
    asset.headers.get("cache-control"),
    "public, max-age=31536000, immutable",
  );
  assert.equal((await fetch(`${consoleBase}/omega/console/assets/missing.js`)).status, 404);
  assert.equal((await fetch(`${consoleBase}/omega/console/.env`)).status, 404);
  assert.equal((await fetch(`${consoleBase}/assets/entry-Ab12Cd34.js`)).status, 404);
});
