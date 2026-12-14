import { beforeAll, describe, expect, it, vi } from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import { endpoints } from "src/utils/axios";

vi.mock("src/utils/Mixpanel", () => ({ resetUser: vi.fn() }));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn() },
}));
vi.mock("src/config-global", () => ({ HOST_API: "https://offline.invalid" }));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: vi.fn(),
  hasRefreshCredential: vi.fn(),
  getRememberMe: vi.fn(),
  processQueue: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setIsRefreshing: vi.fn(),
  setSession: vi.fn(),
}));

const check = (url) => validateContractedRequestConfig({ method: "get", url });

beforeAll(async () => {
  await loadOpenApiContract();
});

// Development builds block requests that don't match the API contract, so a
// login URL the contract rejects never reaches the server.
describe("social login URLs match the API contract", () => {
  it.each([
    ["default sign-in", ["google"]],
    ["account chooser", ["google", undefined, { selectAccount: true }]],
    ["onboarding token", ["github", "tok"]],
  ])("%s", (_name, args) => {
    const url = endpoints.auth.service(...args);
    const result = check(url);
    expect(result.skipped).not.toBe(true);
    expect(result.ok).toBe(true);
  });

  it("asks for the Google account chooser with a boolean flag", () => {
    expect(
      endpoints.auth.service("google", undefined, { selectAccount: true }),
    ).toContain("select_account=true");
    expect(endpoints.auth.service("google")).not.toContain("select_account");
  });
});
