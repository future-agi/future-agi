import type { InternalAxiosRequestConfig } from "axios";
import { afterEach, describe, expect, it, vi } from "vitest";
import { responseFixture } from "./fixtures";

// Production builds must validate host update status with its dedicated Zod
// schema without ever downloading the multi-MB generated OpenAPI contract.
vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  resetPostHogUser: vi.fn(),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: () => false,
  hasRefreshCredential: () => true,
  getRememberMe: () => true,
  processQueue: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setIsRefreshing: vi.fn(),
  setSession: vi.fn(),
}));

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

async function fetchInProductionBuild(data: unknown) {
  vi.stubEnv("MODE", "production");
  vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "");
  vi.resetModules();
  const lazy = await import("src/api/contracts/openapi-contract-lazy");
  const { default: axios } = await import("src/utils/axios");
  const { fetchHostUpdateStatus } = await import(
    "src/api/hostUpdates/host-update-status"
  );

  expect(import.meta.env.MODE).toBe("production");
  expect(lazy.responseContractChecksEnabled()).toBe(false);
  expect(lazy.loadedOpenApiContract()).toBeUndefined();

  const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => ({
    status: 200,
    statusText: "OK",
    headers: {},
    data,
    config,
  }));
  axios.defaults.adapter = adapter;
  const result = await fetchHostUpdateStatus({
    signal: undefined,
    organizationId: "org-a",
  });

  expect(adapter).toHaveBeenCalledTimes(1);
  expect(adapter.mock.calls[0][0]).toMatchObject({
    method: "get",
    url: "/api/host-update-status/",
  });
  expect(lazy.loadedOpenApiContract()).toBeUndefined();
  return result;
}

describe("host update status in production builds", () => {
  it("validates a valid report without loading the OpenAPI contract", async () => {
    const result = await fetchInProductionBuild(responseFixture());

    expect(result).toMatchObject({ availability: "available" });
    expect(result.snapshot).not.toBeNull();
  });

  it("rejects a malformed report without loading the OpenAPI contract", async () => {
    const data = responseFixture() as {
      result: { snapshot: Record<string, unknown> };
    };
    data.result.snapshot.private_path = "/secret";

    expect(await fetchInProductionBuild(data)).toMatchObject({
      availability: "unavailable",
      reason_code: "malformed",
      snapshot: null,
    });
  });

  it("normalizes payloads synchronously without loading the OpenAPI contract", async () => {
    vi.stubEnv("MODE", "production");
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "");
    vi.resetModules();
    const lazy = await import("src/api/contracts/openapi-contract-lazy");
    const { normalizeHostUpdateStatus } = await import(
      "src/api/hostUpdates/host-update-status"
    );

    expect(lazy.loadedOpenApiContract()).toBeUndefined();
    const valid = responseFixture();
    expect(normalizeHostUpdateStatus(valid)).toEqual(valid.result);
    expect(normalizeHostUpdateStatus({})).toMatchObject({
      availability: "unavailable",
      reason_code: "malformed",
      snapshot: null,
    });
    expect(lazy.loadedOpenApiContract()).toBeUndefined();
  });
});
