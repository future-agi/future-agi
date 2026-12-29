import { execFileSync } from "node:child_process";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { endpoints } from "src/utils/axios";
import { isAuditLogConfigured } from "src/api/develop/dataset-access";
import { API_SURFACE_PATHS } from "../api-surface.generated";
import { API_CONTRACT_EXCEPTIONS } from "../api-contract-exceptions";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, "../../../..");

describe("dataset access, sharing policy, and audit log API registry contract", () => {
  it("registers datasetAccess, workspaceSharingPolicy, and auditLog in Swagger API_SURFACE_PATHS via apiPath()", () => {
    expect(API_SURFACE_PATHS["/model-hub/datasets/{dataset_id}/access/"]).toEqual(
      ["get", "post", "put"],
    );
    expect(
      API_SURFACE_PATHS["/model-hub/workspaces/{workspace_id}/sharing-policy/"],
    ).toEqual(["get", "put"]);
    expect(API_SURFACE_PATHS["/model-hub/audit/"]).toEqual(["get"]);

    expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(
      "/model-hub/datasets/{dataset_id}/access/",
    );
    expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(
      "/model-hub/workspaces/{workspace_id}/sharing-policy/",
    );
    expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty("/model-hub/audit/");

    expect(endpoints.develop.datasetAccess("ds-123")).toBe(
      "/model-hub/datasets/ds-123/access/",
    );
    expect(endpoints.develop.datasetAccess("ds/with space")).toBe(
      "/model-hub/datasets/ds%2Fwith%20space/access/",
    );
    expect(endpoints.develop.workspaceSharingPolicy("ws-456")).toBe(
      "/model-hub/workspaces/ws-456/sharing-policy/",
    );
    expect(endpoints.develop.auditLog).toBe("/model-hub/audit/");
    expect(isAuditLogConfigured()).toBe(true);
  });

  it("passes check-api-endpoint-registry-contract with zero raw or unmarked paths and ratcheted exception caps", () => {
    const out = execFileSync(
      process.execPath,
      [path.join(frontendRoot, "scripts", "check-api-endpoint-registry-contract.mjs")],
      { cwd: frontendRoot, encoding: "utf8" },
    );
    expect(out).toContain("raw registry paths: 0/0");
    expect(out).toContain("unmarked uncontracted paths: 0/0");
    expect(out).toMatch(/apiPath calls backed by Swagger: (\d+)\/\1/);

    const regMatch = out.match(/contract exception paths: (\d+)\/(\d+)/);
    expect(regMatch).not.toBeNull();
    expect(Number(regMatch[1])).toBeLessThanOrEqual(Number(regMatch[2]));
    expect(Number(regMatch[2])).toBeLessThanOrEqual(22);

    const manifestMatch = out.match(
      /contract exception manifest paths: (\d+)\/(\d+)/,
    );
    expect(manifestMatch).not.toBeNull();
    expect(Number(manifestMatch[1])).toBeLessThanOrEqual(
      Number(manifestMatch[2]),
    );
    expect(Number(manifestMatch[2])).toBeLessThanOrEqual(45);
  });
});
