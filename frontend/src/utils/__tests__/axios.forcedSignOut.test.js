import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const jwtMocks = vi.hoisted(() => ({
  getRememberMe: vi.fn(),
  hasRefreshCredential: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setSession: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: vi.fn(() => false),
  setIsRefreshing: vi.fn(),
  addToQueue: vi.fn(),
  processQueue: vi.fn(),
}));

const posthogMocks = vi.hoisted(() => ({
  resetPostHogUser: vi.fn(),
}));

vi.mock("src/auth/context/jwt/utils", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ...jwtMocks,
  };
});

vi.mock("src/utils/PostHog/posthog", () => posthogMocks);

vi.mock("src/api/contracts/openapi-contract-lazy", () => ({
  checkRequestContract: (cfg) => cfg,
  checkResponseContract: (res) => Promise.resolve(res),
}));

import axiosInstance from "src/utils/axios";

describe("axios 401 forced sign-out", () => {
  const originalLocation = window.location;

  beforeEach(() => {
    vi.clearAllMocks();
    jwtMocks.getIsRefreshing.mockReturnValue(false);
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: {
        href: "https://app.example.com/dashboard/develop",
        pathname: "/dashboard/develop",
        replace: vi.fn(),
      },
    });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  it("clears the session and returns immediately without attempting a token refresh", async () => {
    jwtMocks.getRememberMe.mockReturnValue(false);
    jwtMocks.hasRefreshCredential.mockReturnValue(false);

    const rejectedHandler = axiosInstance.interceptors.response.handlers.find(
      (h) => typeof h?.rejected === "function",
    ).rejected;

    const unauthorizedError = {
      config: { url: "/api/v1/projects/", headers: {} },
      response: { status: 401, data: { detail: "Token expired" } },
    };

    await expect(rejectedHandler(unauthorizedError)).rejects.toBe(
      unauthorizedError,
    );

    expect(jwtMocks.setSession).toHaveBeenCalledTimes(1);
    expect(jwtMocks.setSession).toHaveBeenCalledWith(null);
    expect(posthogMocks.resetPostHogUser).toHaveBeenCalledTimes(1);
    expect(jwtMocks.clearTokens).toHaveBeenCalledTimes(1);
    expect(window.location.href).toBe("/auth/jwt/login");
    expect(jwtMocks.setIsRefreshing).not.toHaveBeenCalled();
    expect(jwtMocks.refreshTokenRequest).not.toHaveBeenCalled();
  });
});
