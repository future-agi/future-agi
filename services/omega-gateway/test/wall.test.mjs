// The route wall admits exactly the fixture manifest's browser routes.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { MANIFEST_ENDPOINT } from "../src/manifest-source.mjs";
import { compileConsoleRouteManifest } from "../src/manifest.mjs";
import { decideIdentity, decideRoute } from "../src/routes.mjs";
import {
  fixtureManifest,
  fixtureManifestSource,
  fixturePolicy,
} from "./helpers.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const raw = fixtureManifestSource();
const manifest = fixtureManifest();
const decide = (method, sample, compiled = manifest) =>
  decideRoute(method, sample, compiled);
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
const concrete = (template) =>
  template.replace(/\{([a-zA-Z0-9]+)\}/g, (_, name) => {
    assert.ok(Object.hasOwn(SAMPLE, name), `missing sample for ${name}`);
    return SAMPLE[name];
  });
const listed = new Set(
  raw.routes.map((route) => `${route.method} ${route.path}`),
);

test("every manifest browser route is admitted for its method, with its classes", () => {
  assert.ok(raw.routes.length > 0);
  for (const route of raw.routes) {
    // The template for a parameter route needs a sample that does not collide with any literal.
    const decision = decide(route.method, concrete(route.path));
    assert.equal(decision.allowed, true, `${route.method} ${route.path}`);
    assert.equal(
      decision.route.path,
      route.path,
      `${route.method} ${concrete(route.path)} matched another template`,
    );
    for (const key of ["role", "body", "timeout", "rate"])
      assert.equal(decision.route[key], route[key]);
    assert.equal(decision.route.credential, route.credential ?? "key");
  }
});

test("no other method reaches a manifest path (default deny per method)", () => {
  for (const route of raw.routes) {
    const sample = concrete(route.path);
    for (const method of METHODS) {
      const decision = decide(method, sample);
      if (!decision.allowed) continue;
      assert.ok(
        listed.has(`${method} ${decision.route.path}`),
        `${method} ${sample} admitted without a manifest entry`,
      );
    }
  }
});

test("no eeOnly route is reachable through the gateway, by any method", () => {
  assert.ok(raw.eeOnly.length > 0);
  for (const route of raw.eeOnly) {
    for (const method of METHODS)
      assert.equal(
        decide(method, concrete(route.path)).allowed,
        false,
        `${method} ${route.path}`,
      );
  }
});

test("unlisted write actions stay closed next to listed actions and role-gated deletes", () => {
  const item = "/workspace/x-fixture/beta/id-1";
  const action = "x-fixture-nudge";
  const actionTemplate = `/workspace/x-fixture/beta/{id}/${action}`;
  const withWrites = fixtureManifest((source) => {
    const example = source.routes.find((route) => route.method === "DELETE");
    source.routes.push(
      { ...example, method: "POST", path: actionTemplate, role: "member" },
      { ...example, path: "/workspace/x-fixture/shared/{id}", role: "member" },
      { ...example, path: "/workspace/x-fixture/alpha/{id}", role: "admin" },
    );
    return source;
  });
  for (const [method, sample] of [
    ["PATCH", item],
    ["DELETE", `${item}/details`],
    ["POST", "/workspace/x-fixture/alpha/new"],
    ["DELETE", "/workspace/x-fixture/alpha"],
    ["POST", "/workspace/x-fixture/shared/x-fixture-awaken"],
    ["POST", "/workspace/x-fixture/shared/renew"],
    ["POST", "/workspace/x-fixture/shared/expand"],
    ["POST", "/workspace/x-fixture/shared/replace"],
    ...["freeze", "unfreeze", "rewind", "skip"].map((verb) => [
      "POST",
      `${item}/${verb}`,
    ]),
  ]) {
    assert.equal(
      decide(method, sample, withWrites).allowed,
      false,
      `${method} ${sample}`,
    );
  }
  assert.equal(
    decide("POST", `${item}/${action}`, withWrites).route.path,
    actionTemplate,
  );
  assert.equal(
    decide("DELETE", "/workspace/x-fixture/shared/id-1", withWrites).route.role,
    "member",
  );
  assert.equal(
    decide("DELETE", "/workspace/x-fixture/alpha/id-1", withWrites).route.role,
    "admin",
  );
});

test("default deny: a route that is not in the manifest is refused, whatever it looks like", () => {
  for (const [method, sample] of [
    ["GET", "/workspace/x-fixture/new-family"],
    ["GET", "/workspace/x-fixture/beta/"],
    ["GET", "/workspace/x-fixture"],
    ["GET", "/"],
    ["POST", "/workspace/x-fixture/platform"],
    ["GET", "/workspace/x-fixture/beta/id-1/details"],
    ["GET", "/workspace/x-fixture/ALPHA"],
  ]) {
    const decision = decide(method, sample);
    assert.equal(decision.allowed, false, `${method} ${sample}`);
    assert.equal(decision.reason, "route_not_in_manifest");
  }
  // Removing one entry closes that method and path, not the other method on the same path.
  const alpha = "/workspace/x-fixture/alpha";
  const trimmed = fixtureManifest((source) => ({
    ...source,
    routes: source.routes.filter(
      (route) => !(route.method === "GET" && route.path === alpha),
    ),
  }));
  assert.deepEqual(decide("GET", alpha, trimmed), {
    allowed: false,
    reason: "route_not_in_manifest",
  });
  assert.equal(decide("GET", alpha).allowed, true);
  assert.equal(decide("POST", alpha, trimmed).allowed, true);
});

test("without a loaded manifest the route decision fails closed", () => {
  for (const { method, path: template } of raw.routes)
    assert.deepEqual(decideRoute(method, concrete(template)), {
      allowed: false,
      reason: "route_not_in_manifest",
    });
});

test("the % rule: encoded names open; encoded separators, dots, percent, controls, unreserved characters and # never do", () => {
  const shelf = "/workspace/x-fixture/shelf";
  const item = `${shelf}/id-1`;
  const entry = `${item}/entries`;
  const reservedName = "x-fixture-reserved";
  const reserved = `${shelf}/${reservedName}`;
  const disguisedNames = [
    `${shelf}/%78${reservedName.slice(1)}`,
    `${shelf}/%58${reservedName.slice(1)}`,
  ];
  const writeTemplate = `${shelf}/{writableLabel}`;
  const withEncodedNames = fixtureManifest((source) => {
    // The write parameter excludes the reserved literal but accepts its raw encoded spelling.
    Object.assign(source.params, {
      label: "[^/]+",
      tail: ".+",
      writableLabel: `(?!${reservedName}$)[^/]+`,
    });
    const sample = source.routes[0];
    source.routes.push(
      { ...sample, path: `${shelf}/{label}` },
      { ...sample, path: `${shelf}/{label}/entries/{tail}` },
      { ...sample, path: reserved },
      {
        ...sample,
        method: "PATCH",
        path: writeTemplate,
        body: "json",
        timeout: "write",
        rate: "write",
      },
    );
    return source;
  });
  const read = (sample) => decide("GET", sample, withEncodedNames);
  const patch = (sample) => decide("PATCH", sample, withEncodedNames);
  assert.equal(read(`${entry}/my%20entry.txt`).allowed, true);
  assert.equal(read(`${shelf}/id%201`).allowed, true);
  // Names produced by encodeURIComponent can be forwarded as-is.
  const name = "naïve plan (v2)!.md";
  assert.equal(read(`${entry}/${encodeURIComponent(name)}`).allowed, true);
  assert.equal(patch(item).route.path, writeTemplate);
  // The plain spelling is read-only and wins over the earlier GET parameter route.
  assert.deepEqual(patch(reserved), {
    allowed: false,
    reason: "route_not_in_manifest",
  });
  assert.equal(read(reserved).route.path, reserved);
  for (const sample of disguisedNames) {
    assert.equal(
      withEncodedNames.match("PATCH", sample)?.route.path,
      writeTemplate,
    );
    assert.deepEqual(patch(sample), { allowed: false, reason: "path_refused" });
  }
  for (const sample of [
    `${entry}/a%2Fb`,
    `${entry}/a%2fb`,
    `${item}%5Cx`,
    `${shelf}/%2E%2E/x`,
    `${entry}/%2e`,
    `${entry}/a%00`,
    `${entry}/a%252F`,
    `${entry}/a%zz`,
    `${entry}/a%`,
    `${shelf}//id-1`,
    `${shelf}/./id-1`,
    `${shelf}/../beta/id-1`,
    `${shelf}\\id-1`,
    item.slice(1),
    `${entry}/a\u0001`,
    // A fragment would be cut by fetch on the way to EE.
    `${item}#/entries`,
    `${shelf}/#x`,
    `${item}#`,
    `${entry}/a#b`,
    // An encoded unreserved character can disguise an otherwise literal segment.
    ...disguisedNames,
    `${shelf}/id%2D1`,
    `${entry}/%61.txt`,
    `${entry}/a%5F`,
    `${entry}/a%7e`,
  ]) {
    const decision = read(sample);
    assert.equal(decision.allowed, false, sample);
    assert.equal(decision.reason, "path_refused", sample);
  }
});

test("role floors and scope parameters are checked against the caller's claims", () => {
  const item = "/workspace/x-fixture/beta/id-1";
  const update = decide("PUT", item);
  assert.equal(update.route.role, "admin");
  assert.deepEqual(
    decideIdentity(update, { role: "member", org_id: "o", workspace_id: "w" }),
    { allowed: false, reason: "role_below_floor" },
  );
  assert.deepEqual(
    decideIdentity(update, { role: "admin", org_id: "o", workspace_id: "w" }),
    { allowed: true },
  );
  assert.deepEqual(
    decideIdentity(update, { role: "owner", org_id: "o", workspace_id: "w" }),
    { allowed: true },
  );
  const remove = decide("DELETE", item);
  assert.equal(remove.route.role, "owner");
  assert.deepEqual(
    decideIdentity(remove, { role: "admin", org_id: "o", workspace_id: "w" }),
    { allowed: false, reason: "role_below_floor" },
  );
  assert.deepEqual(
    decideIdentity(remove, { role: "member", org_id: "o", workspace_id: "w" }),
    { allowed: false, reason: "role_below_floor" },
  );
  assert.deepEqual(
    decideIdentity(remove, { role: "owner", org_id: "o", workspace_id: "w" }),
    { allowed: true },
  );
  // A browser route with an organization scope parameter must name the caller's own org.
  const scoped = fixtureManifest((source) => {
    source.params.org = source.params.id;
    source.scopeParams.org = "orgId";
    source.routes.push({
      method: "GET",
      path: "/workspace/x-fixture/by-org/{org}/x-fixture-glance",
      role: "member",
      body: "none",
      timeout: "read",
      rate: "read",
    });
    return source;
  });
  const decision = decide(
    "GET",
    "/workspace/x-fixture/by-org/org-a/x-fixture-glance",
    scoped,
  );
  assert.deepEqual(
    decideIdentity(decision, {
      role: "member",
      org_id: "org-a",
      workspace_id: "w",
    }),
    { allowed: true },
  );
  assert.deepEqual(
    decideIdentity(decision, {
      role: "member",
      org_id: "org-b",
      workspace_id: "w",
    }),
    { allowed: false, reason: "scope_pivot" },
  );
});

test("the compiler is strict: a typo can never widen the wall", () => {
  const replaceFirst = (patch) => ({
    ...raw,
    routes: [{ ...raw.routes[0], ...patch }, ...raw.routes.slice(1)],
  });
  const bad = [
    [{ ...raw, extra: true }, /missing or unknown fields/],
    [
      { ...raw, routes: [...raw.routes, { ...raw.routes[0] }] },
      /Duplicate manifest route/,
    ],
    [replaceFirst({ rate: "unlimited" }), /unknown rate class/],
    [replaceFirst({ role: "viewer" }), /unknown role class/],
    [replaceFirst({ path: "/x-fixture-ee/alpha" }), /wrong manifest list/],
    [
      replaceFirst({ path: "/workspace/x-fixture/{nope}" }),
      /undeclared parameter/,
    ],
    [
      replaceFirst({ path: "/workspace/x-fixture/Alpha" }),
      /invalid literal segment/,
    ],
    [replaceFirst({ method: "HEAD" }), /method HEAD is not supported/],
    [replaceFirst({ note: "x" }), /missing or unknown fields/],
    [
      { ...raw, schemaVersion: "console-route-manifest/v2" },
      /Unsupported route manifest schema/,
    ],
    [
      {
        ...raw,
        eeOnly: [{ ...raw.eeOnly[0], path: "/workspace/x-fixture/alpha" }],
      },
      /wrong manifest list/,
    ],
  ];
  const { triggerSignature } = fixturePolicy();
  const compile = (source) =>
    compileConsoleRouteManifest(source, {
      triggerSignatureRoutes: triggerSignature,
    });
  assert.doesNotThrow(() => compile(raw));
  for (const [source, reason] of bad)
    assert.throws(() => compile(source), reason);
});

test("manifest compiler accepts eeOnly /os routes and keeps them closed on the browser surface", () => {
  const { triggerSignature } = fixturePolicy();
  const withOsEeOnly = {
    ...raw,
    eeOnly: [
      ...raw.eeOnly,
      { ...raw.eeOnly[0], method: "GET", path: "/os/connectors" },
      { ...raw.eeOnly[0], method: "GET", path: "/os/custom-connectors" },
    ],
  };
  const compiled = compileConsoleRouteManifest(withOsEeOnly, {
    triggerSignatureRoutes: triggerSignature,
  });
  assert.equal(decide("GET", "/os/connectors", compiled).allowed, false);
  assert.equal(decide("GET", "/os/custom-connectors", compiled).allowed, false);
});

test("a member can read a listed read-only route while related paths and other methods stay closed", () => {
  const readOnly = "/workspace/x-fixture/platform";
  const status = decide("GET", readOnly);
  assert.equal(status.allowed, true);
  const { role, body, timeout, rate } = status.route;
  assert.deepEqual(
    { role, body, timeout, rate },
    { role: "member", body: "none", timeout: "read", rate: "read" },
  );
  assert.deepEqual(
    decideIdentity(status, { role: "member", org_id: "o", workspace_id: "w" }),
    { allowed: true },
  );
  for (const method of METHODS.filter((name) => name !== "GET")) {
    assert.equal(
      decide(method, readOnly).allowed,
      false,
      `${method} ${readOnly}`,
    );
  }
  for (const [method, sample] of [
    ["POST", `${readOnly}/details`],
    ["POST", `${readOnly}/x-fixture-revive`],
    ["GET", `${readOnly}/notices`],
    ["POST", `${readOnly}/notices`],
    ["GET", `${readOnly}/notices/n-1`],
    ["GET", `${readOnly}/rules`],
    ["PUT", `${readOnly}/rules`],
  ]) {
    assert.deepEqual(
      decide(method, sample),
      { allowed: false, reason: "route_not_in_manifest" },
      `${method} ${sample}`,
    );
  }
  assert.equal(
    raw.eeOnly.some((route) => route.path.startsWith(readOnly)),
    false,
  );
});

test("no hand-written route rule exists outside the manifest compiler", () => {
  const src = path.join(here, "..", "src");
  // Look for any hardcoded path family, not just a list of families known to EE.
  const regexSegment = /\\\/[a-z][a-z0-9-]*\b/i;
  const pathFamily = /["'`]\/[a-z][a-z0-9_-]*\//i;
  function* modules(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const filename = path.join(dir, entry.name);
      if (
        entry.isDirectory() &&
        entry.name !== "ee" &&
        !entry.name.startsWith(".")
      ) {
        yield* modules(filename);
      } else if (
        entry.isFile() &&
        entry.name.endsWith(".mjs") &&
        !entry.name.startsWith(".")
      ) {
        yield filename;
      }
    }
  }
  for (const filename of modules(src)) {
    const file = path.relative(src, filename);
    if (file === "manifest.mjs") continue;
    const text = fs.readFileSync(filename, "utf8");
    for (const [index, rawLine] of text.split("\n").entries()) {
      const line = rawLine.trim();
      if (line.startsWith("//")) continue;
      const location = `${file}:${index + 1}`;
      // A MIME type escape in static serving is not a path segment.
      const regexInput =
        file === "console-origin.mjs"
          ? line.replace(String.raw`/text\/html/`, "")
          : line;
      assert.doesNotMatch(
        regexInput,
        regexSegment,
        `${location} has a route regex`,
      );
      // The manifest fetch and the static Console mount are not route admission rules.
      if (
        (file === "manifest-source.mjs" &&
          line ===
            `export const MANIFEST_ENDPOINT = "${MANIFEST_ENDPOINT}";`) ||
        (file === "console-origin.mjs" &&
          /^(?:const CONSOLE_BASE_PATH|export const CSP_REPORT_PATH) = /.test(
            line,
          ))
      )
        continue;
      assert.doesNotMatch(line, pathFamily, `${location} has a route literal`);
    }
  }
});
