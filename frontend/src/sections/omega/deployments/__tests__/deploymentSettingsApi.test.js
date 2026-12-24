import { describe, expect, it, vi } from "vitest";

import {
  createDeploymentSettingsApi,
  deploymentSettingsRoutes,
  isValidHealthPath,
  isValidPublicKeyPem,
  parseEnvLines,
  splitCommandLine,
} from "../api/deploymentSettingsApi";
import { createDeploymentsApi } from "../api/deploymentsApi";
import { ID, detailView, realApi } from "./helpers";

describe("deploymentSettingsApi parsers and validators", () => {
  it("parses valid NAME=value env lines and rejects malformed lines", () => {
    expect(parseEnvLines("FOO=bar\n\nBAZ=hello=world\n")).toEqual({
      FOO: "bar",
      BAZ: "hello=world",
    });
    expect(parseEnvLines("123BAD=1")).toBeNull();
    expect(parseEnvLines("MISSING_EQUALS")).toBeNull();
  });

  it("splits shell command lines with quotes and rejects unclosed quotes", () => {
    expect(splitCommandLine('npm run "db:migrate" -- --dry-run')).toEqual([
      "npm",
      "run",
      "db:migrate",
      "--",
      "--dry-run",
    ]);
    expect(splitCommandLine("echo 'hello world'")).toEqual([
      "echo",
      "hello world",
    ]);
    expect(splitCommandLine('echo "unterminated')).toBeNull();
    expect(splitCommandLine("   ")).toBeNull();
  });

  it("validates health-check paths and PEM public keys", () => {
    expect(isValidHealthPath("/healthz")).toBe(true);
    expect(isValidHealthPath("/api/v1/health")).toBe(true);
    expect(isValidHealthPath("healthz")).toBe(false);
    expect(isValidHealthPath("//double")).toBe(false);
    expect(isValidHealthPath("/health?check=1")).toBe(false);
    expect(isValidHealthPath("/a/../b")).toBe(false);

    expect(
      isValidPublicKeyPem(
        "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAtest\n-----END PUBLIC KEY-----",
      ),
    ).toBe(true);
    expect(
      isValidPublicKeyPem(
        "-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----",
      ),
    ).toBe(false);
  });

  it("rejects unsafe path segments on route builders", () => {
    expect(() => deploymentSettingsRoutes.one("../etc")).toThrow(TypeError);
    expect(() => deploymentSettingsRoutes.revisionEnv(ID, 0)).toThrow(TypeError);
    expect(() => deploymentSettingsRoutes.domain(ID, "../bad")).toThrow(TypeError);
  });
});

describe("deploymentSettingsApi wire contracts", () => {
  it("wires all PATCH record-only settings with expectedVersion and Idempotency-Key", async () => {
    const calls = [];
    const { api } = realApi((route, init) => {
      calls.push({
        route,
        method: init.method,
        body: init.body ? JSON.parse(init.body) : null,
        key: init.headers["Idempotency-Key"],
      });
      return [200, { deployment: detailView({ metadataVersion: 4 }) }];
    });

    await api.updateMetadata(
      ID,
      { expectedVersion: 3, displayName: "Support Bot", description: "Prod" },
      { idempotencyKey: "k-meta" },
    );
    await api.updateTags(
      ID,
      { expectedVersion: 3, tags: { env: "prod" } },
      { idempotencyKey: "k-tags" },
    );
    await api.updateRateLimit(
      ID,
      { expectedVersion: 3, rateLimit: { requestsPerMinute: 120, burst: 20 } },
      { idempotencyKey: "k-rl" },
    );
    await api.updateMaintenance(
      ID,
      {
        expectedVersion: 3,
        maintenance: { enabled: true, message: "Upgrading", retryAfterSeconds: 300 },
      },
      { idempotencyKey: "k-maint" },
    );
    await api.updateAutoRollback(
      ID,
      { expectedVersion: 3, autoRollback: { enabled: true, unhealthyForSeconds: 180 } },
      { idempotencyKey: "k-ar" },
    );
    await api.updatePreDeploy(
      ID,
      { expectedVersion: 3, preDeploy: { command: ["npm", "run", "migrate"], timeoutSeconds: 120 } },
      { idempotencyKey: "k-pd" },
    );
    await api.updateVerifiedImages(
      ID,
      { expectedVersion: 3, requireVerifiedImages: "built" },
      { idempotencyKey: "k-vi" },
    );
    await api.updateWaitForCi(
      ID,
      { expectedVersion: 3, waitForCi: { enabled: true, timeoutMinutes: 30 } },
      { idempotencyKey: "k-ci" },
    );

    expect(calls).toHaveLength(8);
    expect(calls.every((c) => c.method === "PATCH")).toBe(true);
    expect(calls.every((c) => c.route === `/workspace/deployments/${ID}`)).toBe(true);
    expect(calls.map((c) => c.key)).toEqual([
      "k-meta",
      "k-tags",
      "k-rl",
      "k-maint",
      "k-ar",
      "k-pd",
      "k-vi",
      "k-ci",
    ]);
    expect(calls[0].body).toEqual({
      expectedVersion: 3,
      displayName: "Support Bot",
      description: "Prod",
    });
    expect(calls[3].body.maintenance.enabled).toBe(true);
  });

  it("sends exact routes and methods for domains, access keys, env groups, alerts, cron, hooks, and resources", async () => {
    const calls = [];
    const omegaJson = vi.fn(async (path, init = {}) => {
      calls.push({ path, method: init.method || "GET", json: init.json, headers: init.headers });
      if (path.endsWith("/domains")) return { domains: [] };
      if (path.endsWith("/access-keys")) return { keys: [], restartRequired: false };
      if (path.endsWith("/env-groups")) return { groups: [] };
      if (path.endsWith("/alerts")) return { alerts: [] };
      if (path.endsWith("/cron-jobs")) return { jobs: [] };
      if (path.endsWith("/deploy-hooks")) return { hooks: [] };
      if (path.endsWith("/notifications")) return { notifications: [], targetKinds: [] };
      if (path.endsWith("/volumes")) return { volumes: [] };
      if (path.endsWith("/events")) return { events: [], verified: true };
      return { ok: true };
    });

    const api = createDeploymentsApi({ omegaJson });

    await api.listDomains(ID);
    await api.addDomain(ID, { hostname: "App.Example.com" }, { idempotencyKey: "k1" });
    await api.verifyDomain(ID, "app.example.com");
    await api.removeDomain(ID, "app.example.com");
    await api.listAccessKeys(ID);
    await api.createAccessKey(ID, { name: "cli" }, { idempotencyKey: "k2" });
    await api.rotateAccessKey(ID, "0123456789abcdef", { idempotencyKey: "k3" });
    await api.revokeAccessKey(ID, "0123456789abcdef", { idempotencyKey: "k4" });
    await api.stopPreviousToken(ID);
    await api.listEnvGroups();
    await api.linkEnvGroup(ID, "grp-0123456789abcdef", { expectedRevision: 2 }, { idempotencyKey: "k5" });
    await api.updateLogRetention(ID, { logRetentionDays: 30 }, { idempotencyKey: "k6" });
    await api.updateRunLimits(ID, { runLimits: { perReplica: 8, queueDepth: 40 } }, { idempotencyKey: "k7" });
    await api.setModelSpendLimit(ID, { monthlyLimitMicros: 50_000_000 });
    await api.listAlerts(ID);
    await api.createAlert(ID, { metric: "error_rate", threshold: 0.1, windowMinutes: 5, minCalls: 20 }, { idempotencyKey: "k8" });
    await api.listCronJobs(ID);
    await api.createCronJob(ID, { schedule: "0 * * * *", path: "/tick", method: "POST" }, { idempotencyKey: "k9" });
    await api.runCronJob(ID, "job-1");
    await api.listDeployHooks(ID);
    await api.createDeployHook(ID, { name: "ci" });
    await api.listNotifications(ID);
    await api.updateMetricsPush(ID, { url: "https://metrics.example.com/write", token: "tok" });
    await api.getActivityEvents(ID);

    expect(calls[1]).toMatchObject({
      path: `/workspace/deployments/${ID}/domains`,
      method: "POST",
      json: { hostname: "app.example.com" },
    });
    expect(calls[2]).toMatchObject({
      path: `/workspace/deployments/${ID}/domains/app.example.com/verify`,
      method: "POST",
    });
    expect(calls[6]).toMatchObject({
      path: `/workspace/deployments/${ID}/access-keys/0123456789abcdef/rotate`,
      method: "POST",
    });
    expect(calls[8]).toMatchObject({
      path: `/workspace/deployments/${ID}/access-token/previous`,
      method: "DELETE",
    });
    expect(calls[10]).toMatchObject({
      path: `/workspace/deployments/${ID}/env-groups/grp-0123456789abcdef`,
      method: "PUT",
      json: { expectedRevision: 2 },
    });
    expect(calls[13]).toMatchObject({
      path: `/workspace/deployments/${ID}/model-spend-limit`,
      method: "PUT",
      json: { monthlyLimitMicros: 50_000_000 },
    });
    expect(calls[18]).toMatchObject({
      path: `/workspace/deployments/${ID}/cron-jobs/job-1/run`,
      method: "POST",
    });
    expect(calls[22]).toMatchObject({
      path: `/workspace/deployments/${ID}/metrics/push`,
      method: "PUT",
    });
  });

  // The server refuses it without the header, and without an empty object.
  it("asks for a new webhook secret the way the server takes it", async () => {
    const omegaJson = vi.fn(async () => ({ secret: "made-up" }));
    const api = createDeploymentSettingsApi({ omegaJson });

    await api.rotateGithubWebhookSecret(ID);
    expect(omegaJson).toHaveBeenCalledWith(
      `/workspace/deployments/${ID}/source/github/webhook-secret`,
      {
        method: "POST",
        json: {},
        headers: { "Idempotency-Key": expect.stringMatching(/\S/) },
      },
    );
  });

  it("rejects invalid client inputs before making network requests", () => {
    const omegaJson = vi.fn();
    const api = createDeploymentSettingsApi({ omegaJson });

    expect(() => api.updateLogRetention(ID, { logRetentionDays: 45 })).toThrow(TypeError);
    expect(() =>
      api.updateRunLimits(ID, { runLimits: { perReplica: 0, queueDepth: 10 } }),
    ).toThrow(TypeError);
    expect(() =>
      api.updateHealthCheck(ID, {
        healthCheck: { path: "no-leading-slash", intervalSeconds: 10, timeoutSeconds: 5 },
      }),
    ).toThrow(TypeError);
    expect(() =>
      api.setModelSpendLimit(ID, { monthlyLimitMicros: -5 }),
    ).toThrow(TypeError);
    expect(() =>
      api.attachVolume(ID, { mountPath: "relative/path", sizeBytes: 1024 }),
    ).toThrow(TypeError);
    expect(omegaJson).not.toHaveBeenCalled();
  });
});
