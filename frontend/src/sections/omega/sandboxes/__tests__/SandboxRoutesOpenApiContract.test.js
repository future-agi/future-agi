import fs from "node:fs";
import path from "node:path";
import { describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";

/**
 * Canonical OpenAPI 3.1 contract snapshot of Omega EE's `/workspace/sandboxes/**`
 * customer routes (matching `packages/server/src/managed-auth/sandbox-route-shapes/*`
 * and `packages/server/src/contracts/customer-openapi.v1.json`).
 *
 * When a sibling omega-ee checkout or `OMEGA_EE_OPENAPI_PATH` is available on disk,
 * this suite ALSO validates against the live EE `customer-openapi.v1.json` file.
 */
const EE_SANDBOXES_OPENAPI_SNAPSHOT = {
  openapi: "3.1.0",
  info: { title: "Omega EE Workspace Sandboxes", version: "v1" },
  paths: {
    "/workspace/sandboxes": { get: {}, post: {} },
    "/workspace/sandboxes/settings": { get: {}, put: {} },
    "/workspace/sandboxes/volumes": { get: {}, post: {} },
    "/workspace/sandboxes/images": { get: {} },
    "/workspace/sandboxes/images/build": { post: {} },
    "/workspace/sandboxes/images/{imageId}": { get: {}, delete: {} },
    "/workspace/sandboxes/images/{imageId}/tag": { post: {} },
    "/workspace/sandboxes/images/{imageId}/warm": { post: {} },
    "/workspace/sandboxes/warm-pool": { get: {} },
    "/workspace/sandboxes/warm-pool/policy": { put: {} },
    "/workspace/sandboxes/{id}": { get: {}, patch: {}, delete: {} },
    "/workspace/sandboxes/{id}/hibernate": { post: {} },
    "/workspace/sandboxes/{id}/pause": { post: {} },
    "/workspace/sandboxes/{id}/resume": { post: {} },
    "/workspace/sandboxes/{id}/fork": { post: {} },
    "/workspace/sandboxes/{id}/resize": { post: {} },
    "/workspace/sandboxes/{id}/metrics": { get: {} },
    "/workspace/sandboxes/{id}/activity": { get: {} },
    "/workspace/sandboxes/{id}/network-policy": { get: {}, put: {} },
    "/workspace/sandboxes/{id}/exec": { post: {} },
    "/workspace/sandboxes/{id}/exec/{execId}/cancel": { post: {} },
    "/workspace/sandboxes/{id}/code": { post: {} },
    "/workspace/sandboxes/{id}/channel/token": { post: {} },
    "/workspace/sandboxes/{id}/files": { get: {} },
    "/workspace/sandboxes/{id}/files/download-url": { post: {} },
    "/workspace/sandboxes/{id}/files/{path}": { get: {}, put: {}, delete: {} },
    "/workspace/sandboxes/{id}/download/{path}": { get: {} },
    "/workspace/sandboxes/{id}/upload/{path}": { put: {} },
    "/workspace/sandboxes/{id}/folders/{path}": { put: {} },
    "/workspace/sandboxes/{id}/move": { post: {} },
    "/workspace/sandboxes/{id}/snapshots": { get: {}, post: {} },
    "/workspace/sandboxes/{id}/snapshots/{snapshotId}": { delete: {} },
    "/workspace/sandboxes/{id}/snapshots/{snapshotId}/restore": { post: {} },
    "/workspace/sandboxes/{id}/services": { get: {}, post: {} },
    "/workspace/sandboxes/{id}/services/{serviceId}/stop": { post: {} },
    "/workspace/sandboxes/{id}/services/{serviceId}/logs": { get: {} },
    "/workspace/sandboxes/{id}/services/{serviceId}/preview-token": { post: {} },
    "/workspace/sandboxes/{id}/auth-proxy": { get: {}, put: {} },
    "/workspace/sandboxes/{id}/auth-proxy/forward": { post: {} },
  },
};

/**
 * Convert an OpenAPI path template (e.g. `/workspace/sandboxes/{id}/files/{path}`)
 * into a RegExp that matches concrete request paths. `{path}` is allowed to span
 * multiple slash-separated segments just like EE's wildcard `files.read` route.
 */
function compileOpenApiTemplate(template) {
  const escaped = template
    .split("/")
    .map((part) => {
      if (part === "{path}") return ".+";
      if (/^\{[^}]+\}$/.test(part)) return "[^/]+";
      return part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    })
    .join("/");
  return new RegExp(`^${escaped}$`);
}

/**
 * Validate every `{ method, path, name }` operation used by FA's sandboxes client
 * against an OpenAPI document's `paths` object. Returns `{ ok, missing }`.
 */
export function validateOperationsAgainstOpenApi(openapiDoc, operations) {
  const entries = Object.entries(openapiDoc?.paths || {}).map(
    ([template, methodsObj]) => ({
      template,
      regex: compileOpenApiTemplate(template),
      methods: new Set(
        Object.keys(methodsObj || {}).map((m) => m.toUpperCase()),
      ),
    }),
  );

  const missing = [];
  for (const op of operations) {
    const method = op.method.toUpperCase();
    const pathname = op.path.split("?")[0];
    const matched = entries.some(
      (entry) => entry.methods.has(method) && entry.regex.test(pathname),
    );
    if (!matched) {
      missing.push(`${op.name}: ${method} ${pathname}`);
    }
  }
  return { ok: missing.length === 0, missing };
}

/**
 * Enumerate every concrete `(method, path)` pair emitted by `sandboxRoutes`
 * and `createSandboxesApi`.
 */
function collectAllSandboxRouteOperations() {
  const ID = "sbx_0123456789abcdef01234567";
  return [
    { name: "list", method: "GET", path: sandboxRoutes.list() },
    { name: "create", method: "POST", path: sandboxRoutes.list() },
    { name: "settings", method: "GET", path: sandboxRoutes.settings() },
    { name: "updateSettings", method: "PUT", path: sandboxRoutes.settings() },
    { name: "get", method: "GET", path: sandboxRoutes.one(ID) },
    { name: "update", method: "PATCH", path: sandboxRoutes.one(ID) },
    { name: "destroy", method: "DELETE", path: sandboxRoutes.one(ID) },
    { name: "hibernate", method: "POST", path: sandboxRoutes.lifecycle(ID, "hibernate") },
    { name: "pause", method: "POST", path: sandboxRoutes.lifecycle(ID, "pause") },
    { name: "resume", method: "POST", path: sandboxRoutes.lifecycle(ID, "resume") },
    { name: "exec", method: "POST", path: sandboxRoutes.exec(ID) },
    { name: "code", method: "POST", path: sandboxRoutes.code(ID) },
    { name: "cancel", method: "POST", path: sandboxRoutes.cancel(ID, "exec_1") },
    { name: "listFiles", method: "GET", path: sandboxRoutes.files(ID) },
    { name: "readFile", method: "GET", path: sandboxRoutes.file(ID, "dir/app.py") },
    { name: "writeFile", method: "PUT", path: sandboxRoutes.file(ID, "dir/app.py") },
    { name: "deleteFile", method: "DELETE", path: sandboxRoutes.file(ID, "dir/app.py") },
    { name: "download", method: "GET", path: sandboxRoutes.download(ID, "dir/app.py") },
    { name: "upload", method: "PUT", path: sandboxRoutes.upload(ID, "dir/app.py") },
    { name: "folder", method: "PUT", path: sandboxRoutes.folder(ID, "dir/sub") },
    { name: "move", method: "POST", path: sandboxRoutes.move(ID) },
    { name: "snapshots", method: "GET", path: sandboxRoutes.snapshots(ID) },
    { name: "createSnapshot", method: "POST", path: sandboxRoutes.snapshots(ID) },
    { name: "deleteSnapshot", method: "DELETE", path: sandboxRoutes.snapshotOne(ID, "snap_1") },
    { name: "restoreSnapshot", method: "POST", path: sandboxRoutes.restore(ID, "snap_1") },
    { name: "activity", method: "GET", path: sandboxRoutes.activity(ID) },
    { name: "fork", method: "POST", path: sandboxRoutes.fork(ID) },
    { name: "metrics", method: "GET", path: sandboxRoutes.metrics(ID) },
    { name: "channelToken", method: "POST", path: sandboxRoutes.channelToken(ID) },
    { name: "services", method: "GET", path: sandboxRoutes.services(ID) },
    { name: "startService", method: "POST", path: sandboxRoutes.services(ID) },
    { name: "stopService", method: "POST", path: sandboxRoutes.serviceStop(ID, "svc_1") },
    { name: "serviceLogs", method: "GET", path: sandboxRoutes.serviceLogs(ID, "svc_1") },
    {
      name: "servicePreviewToken",
      method: "POST",
      path: sandboxRoutes.servicePreviewToken(ID, "svc_1"),
    },
    { name: "networkPolicy", method: "GET", path: sandboxRoutes.networkPolicy(ID) },
    { name: "updateNetworkPolicy", method: "PUT", path: sandboxRoutes.networkPolicy(ID) },
    { name: "volumes", method: "GET", path: sandboxRoutes.volumes() },
    { name: "resize", method: "POST", path: sandboxRoutes.resize(ID) },
    { name: "downloadUrl", method: "POST", path: sandboxRoutes.downloadUrl(ID) },
    { name: "images", method: "GET", path: sandboxRoutes.images() },
    { name: "imageBuild", method: "POST", path: sandboxRoutes.imageBuild() },
    { name: "imageOne", method: "GET", path: sandboxRoutes.imageOne("img_1") },
    { name: "imageTag", method: "POST", path: sandboxRoutes.imageTag("img_1") },
    { name: "imageWarm", method: "POST", path: sandboxRoutes.imageWarm("img_1") },
    { name: "warmPool", method: "GET", path: sandboxRoutes.warmPool() },
    { name: "warmPoolPolicy", method: "PUT", path: sandboxRoutes.warmPoolPolicy() },
    { name: "authProxy", method: "GET", path: sandboxRoutes.authProxy(ID) },
    { name: "updateAuthProxy", method: "PUT", path: sandboxRoutes.authProxy(ID) },
    { name: "authProxyForward", method: "POST", path: sandboxRoutes.authProxyForward(ID) },
  ];
}

function resolveLiveEeOpenApiPath() {
  const candidates = [
    process.env.OMEGA_EE_OPENAPI_PATH,
    path.resolve(
      process.cwd(),
      "../../worktrees/w14-compose-omega-ee/packages/server/src/contracts/customer-openapi.v1.json",
    ),
    "/Volumes/nikm4/omega-launch/worktrees/w14-compose-omega-ee/packages/server/src/contracts/customer-openapi.v1.json",
  ].filter(Boolean);
  return candidates.find((p) => fs.existsSync(p)) || null;
}

describe("OME-1386: EE OpenAPI contract check for sandboxRoutes and createSandboxesApi", () => {
  it("validates every sandboxRoutes method + path against the EE OpenAPI schema and rejects removed routes", () => {
    const operations = collectAllSandboxRouteOperations();
    const result = validateOperationsAgainstOpenApi(
      EE_SANDBOXES_OPENAPI_SNAPSHOT,
      operations,
    );
    expect(result.missing).toEqual([]);
    expect(result.ok).toBe(true);

    // None of the obsolete non-existent routes may exist in sandboxRoutes or the schema.
    for (const obsolete of ["start", "stop", "restart", "logs"]) {
      expect(sandboxRoutes[obsolete]).toBeUndefined();
      expect(
        EE_SANDBOXES_OPENAPI_SNAPSHOT.paths[`/workspace/sandboxes/{id}/${obsolete}`],
      ).toBeUndefined();
    }
  });

  it("fails the contract check when a used EE operation is removed from a mutated copy of the schema", () => {
    const operations = collectAllSandboxRouteOperations();

    // Remove POST /workspace/sandboxes/{id}/hibernate from a cloned schema
    const withoutHibernate = structuredClone(EE_SANDBOXES_OPENAPI_SNAPSHOT);
    delete withoutHibernate.paths["/workspace/sandboxes/{id}/hibernate"];
    const hibernateResult = validateOperationsAgainstOpenApi(
      withoutHibernate,
      operations,
    );
    expect(hibernateResult.ok).toBe(false);
    expect(hibernateResult.missing).toContain(
      "hibernate: POST /workspace/sandboxes/sbx_0123456789abcdef01234567/hibernate",
    );

    // Remove GET /workspace/sandboxes/{id}/activity from a cloned schema
    const withoutActivity = structuredClone(EE_SANDBOXES_OPENAPI_SNAPSHOT);
    delete withoutActivity.paths["/workspace/sandboxes/{id}/activity"];
    const activityResult = validateOperationsAgainstOpenApi(
      withoutActivity,
      operations,
    );
    expect(activityResult.ok).toBe(false);
    expect(activityResult.missing).toContain(
      "activity: GET /workspace/sandboxes/sbx_0123456789abcdef01234567/activity",
    );
  });

  it("wires live createSandboxesApi calls (hibernate, pause, resume, activity, resize) strictly to EE OpenAPI operations", async () => {
    const recorded = [];
    const fetchImpl = vi.fn(async (url, init = {}) => {
      const parsed = new URL(String(url), "https://app.invalid");
      const apiPath = parsed.pathname.replace(/^\/omega\/api/, "");
      recorded.push({
        name: `${init.method || "GET"} ${apiPath}`,
        method: init.method || "GET",
        path: apiPath,
      });
      return new Response(
        JSON.stringify({
          sandbox: { id: "sbx_1", state: "active", limits: { cpus: 2, memoryMb: 4096 } },
          events: [],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    });

    const client = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl,
      mintAssertion: async () => ({
        token: "omega_delegate_test.a.b",
        expiresAt: Date.now() + 45_000,
      }),
      sleep: vi.fn(async () => {}),
    });
    const api = createSandboxesApi({
      omegaJson: client.omegaJson,
      omegaFetch: client.omegaFetch,
    });

    await api.hibernate("sbx_1");
    await api.pause("sbx_1");
    await api.resume("sbx_1");
    await api.activity("sbx_1");
    await api.resize("sbx_1", { cpu: 2, memoryMb: 4096 });

    const validation = validateOperationsAgainstOpenApi(
      EE_SANDBOXES_OPENAPI_SNAPSHOT,
      recorded,
    );
    expect(validation.missing).toEqual([]);
    expect(validation.ok).toBe(true);
    expect(
      recorded.some((r) => /\/(start|stop|restart|logs)$/.test(r.path)),
    ).toBe(false);
  });

  it("matches live EE customer-openapi.v1.json for all delegated core sandbox operations when present", () => {
    const livePath = resolveLiveEeOpenApiPath();
    if (!livePath) return;

    const liveOpenApi = JSON.parse(fs.readFileSync(livePath, "utf8"));
    const ID = "sbx_0123456789abcdef01234567";
    const coreDelegatedOps = [
      { name: "list", method: "GET", path: sandboxRoutes.list() },
      { name: "create", method: "POST", path: sandboxRoutes.list() },
      { name: "settings", method: "GET", path: sandboxRoutes.settings() },
      { name: "updateSettings", method: "PUT", path: sandboxRoutes.settings() },
      { name: "get", method: "GET", path: sandboxRoutes.one(ID) },
      { name: "update", method: "PATCH", path: sandboxRoutes.one(ID) },
      { name: "destroy", method: "DELETE", path: sandboxRoutes.one(ID) },
      { name: "hibernate", method: "POST", path: sandboxRoutes.lifecycle(ID, "hibernate") },
      { name: "pause", method: "POST", path: sandboxRoutes.lifecycle(ID, "pause") },
      { name: "resume", method: "POST", path: sandboxRoutes.lifecycle(ID, "resume") },
      { name: "activity", method: "GET", path: sandboxRoutes.activity(ID) },
      { name: "exec", method: "POST", path: sandboxRoutes.exec(ID) },
      { name: "cancel", method: "POST", path: sandboxRoutes.cancel(ID, "exec_1") },
      { name: "listFiles", method: "GET", path: sandboxRoutes.files(ID) },
      { name: "readFile", method: "GET", path: sandboxRoutes.file(ID, "a.txt") },
      { name: "writeFile", method: "PUT", path: sandboxRoutes.file(ID, "a.txt") },
      { name: "deleteFile", method: "DELETE", path: sandboxRoutes.file(ID, "a.txt") },
      { name: "snapshots", method: "GET", path: sandboxRoutes.snapshots(ID) },
      { name: "createSnapshot", method: "POST", path: sandboxRoutes.snapshots(ID) },
      { name: "deleteSnapshot", method: "DELETE", path: sandboxRoutes.snapshotOne(ID, "snap_1") },
      { name: "restoreSnapshot", method: "POST", path: sandboxRoutes.restore(ID, "snap_1") },
      { name: "networkPolicy", method: "GET", path: sandboxRoutes.networkPolicy(ID) },
      { name: "updateNetworkPolicy", method: "PUT", path: sandboxRoutes.networkPolicy(ID) },
    ];

    const liveResult = validateOperationsAgainstOpenApi(
      liveOpenApi,
      coreDelegatedOps,
    );
    expect(liveResult.missing).toEqual([]);
    expect(liveResult.ok).toBe(true);

    // Negative mutation against a cloned copy of the actual EE OpenAPI spec
    const mutatedLive = structuredClone(liveOpenApi);
    delete mutatedLive.paths["/workspace/sandboxes/{id}/activity"];
    const mutatedResult = validateOperationsAgainstOpenApi(
      mutatedLive,
      coreDelegatedOps,
    );
    expect(mutatedResult.ok).toBe(false);
    expect(mutatedResult.missing).toContain(
      `activity: GET /workspace/sandboxes/${ID}/activity`,
    );
  });
});
