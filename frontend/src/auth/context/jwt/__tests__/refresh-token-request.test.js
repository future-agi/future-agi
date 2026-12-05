import { describe, it, expect, vi, beforeEach } from "vitest";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post, defaults: { headers: { common: {} } } },
  endpoints: {
    auth: {
      refreshToken: "/accounts/token/refresh/",
    },
  },
}));

vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn().mockResolvedValue("captcha-token"),
}));

import { getRecaptchaToken } from "src/utils/recaptchaService";
import { refreshTokenRequest } from "../utils";

describe("refreshTokenRequest", () => {
  beforeEach(() => {
    post.mockReset();
    getRecaptchaToken.mockClear();
    localStorage.clear();
  });

  it("posts only the refresh field without a reCAPTCHA token", async () => {
    localStorage.setItem("refreshToken", "r1");
    post.mockResolvedValue({ data: { access: "a1" } });

    await refreshTokenRequest();

    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith(
      "/accounts/token/refresh/",
      { refresh: "r1" },
      expect.anything(),
    );
    expect(post.mock.calls[0][1]).toStrictEqual({ refresh: "r1" });
    expect(getRecaptchaToken).not.toHaveBeenCalled();
  });

  it("rejects without a request when no refresh token is stored", async () => {
    await expect(refreshTokenRequest()).rejects.toThrow("No refresh token");

    expect(post).not.toHaveBeenCalled();
    expect(getRecaptchaToken).not.toHaveBeenCalled();
  });
});
