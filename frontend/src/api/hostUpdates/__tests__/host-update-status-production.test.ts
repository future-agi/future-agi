import type { InternalAxiosRequestConfig } from "axios";
import { afterEach, describe, expect, it, vi } from "vitest";
import { responseFixture } from "./fixtures";

// Test builds load the contract when the lazy module is first imported, so
// these tests stub a production build and import fresh modules. Then the
// contract is loaded only by fetchHostUpdateStatus itself.
vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  resetPostHogUser: vi.fn(),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: () => false,
  getRefreshToken: () => "synthetic-refresh-token",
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
  expect(lazy.loadedOpenApiContract()).toBeDefined();
  return result;
}

describe("host update status in production builds", () => {
  it("loads the contract before checking a valid report", async () => {
    const result = await fetchInProductionBuild(responseFixture());

    expect(result).toMatchObject({ availability: "available" });
    expect(result.snapshot).not.toBeNull();
  });

  it("loads the contract before rejecting a malformed report", async () => {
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
});
