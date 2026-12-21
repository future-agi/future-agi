import { describe, expect, it, vi, beforeEach } from "vitest";

const { mockBootstrap, mockIsSessionReplaced } = vi.hoisted(() => ({
  mockBootstrap: vi.fn(),
  mockIsSessionReplaced: vi.fn(() => false),
}));

vi.mock("src/auth/bootstrap-current-user", () => ({
  bootstrapCurrentUser: mockBootstrap,
  isSessionReplaced: mockIsSessionReplaced,
}));

import { readStoredSession } from "src/auth/context/jwt/auth-provider";

describe("readStoredSession transient retry", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockIsSessionReplaced.mockReturnValue(false);
  });

  it("retries transient 5xx/network failures up to 3 attempts and resolves", async () => {
    mockBootstrap
      .mockRejectedValueOnce({ statusCode: 503, message: "Unavailable" })
      .mockRejectedValueOnce({ message: "timeout of 15000ms exceeded" })
      .mockResolvedValueOnce({ user: { id: "u1" }, accessToken: "tok" });

    const result = await readStoredSession("tok");
    expect(result).toEqual({ user: { id: "u1" }, accessToken: "tok" });
    expect(mockBootstrap).toHaveBeenCalledTimes(3);
  });

  it("does not retry 4xx auth errors or user_not_found", async () => {
    const unauthorized = { statusCode: 401, message: "Unauthorized" };
    mockBootstrap.mockRejectedValueOnce(unauthorized);

    await expect(readStoredSession("tok")).rejects.toBe(unauthorized);
    expect(mockBootstrap).toHaveBeenCalledTimes(1);

    mockBootstrap.mockReset();
    const notFound = { code: "user_not_found", message: "Not found" };
    mockBootstrap.mockRejectedValueOnce(notFound);

    await expect(readStoredSession("tok")).rejects.toBe(notFound);
    expect(mockBootstrap).toHaveBeenCalledTimes(1);
  });
});
