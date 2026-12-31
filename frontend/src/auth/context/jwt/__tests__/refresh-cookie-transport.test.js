import { AxiosHeaders } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(async () => "synthetic-captcha"),
}));

import axiosInstance, {
  endpoints,
  startsProviderSignIn,
  usesCookieTokenTransport,
} from "src/utils/axios";
import { getRecaptchaToken } from "src/utils/recaptchaService";

import {
  adoptRefreshCookie,
  clearTokens,
  dropSosRefreshToken,
  hasRefreshCredential,
  refreshTokenRequest,
} from "../utils";
import { TOKEN_TRANSPORT_HEADER } from "../refresh-credential";

// The refresh token lives in the API's HttpOnly fi_refresh cookie; scripts
// never see it (OME-1712).
describe("refresh token transport", () => {
  beforeEach(() => {
    localStorage.clear();
    getRecaptchaToken.mockClear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("refreshes through the cookie, with no refresh token in the body", async () => {
    adoptRefreshCookie();
    const post = vi
      .spyOn(axiosInstance, "post")
      .mockResolvedValue({ data: { access: "synthetic-access" } });

    await refreshTokenRequest();

    expect(post).toHaveBeenCalledWith(
      endpoints.auth.refreshToken,
      {},
      expect.objectContaining({
        withCredentials: true,
        headers: expect.objectContaining({
          [TOKEN_TRANSPORT_HEADER]: "cookie",
        }),
      }),
    );
    expect(getRecaptchaToken).not.toHaveBeenCalled();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(hasRefreshCredential()).toBe(true);
  });

  it("moves a refresh token an older version stored into the cookie once", async () => {
    localStorage.setItem("refreshToken", "synthetic-legacy-refresh");
    const post = vi
      .spyOn(axiosInstance, "post")
      .mockResolvedValue({ data: { access: "synthetic-access" } });

    await refreshTokenRequest();

    expect(post.mock.calls[0][1]).toEqual({
      refresh: "synthetic-legacy-refresh",
    });
    expect(getRecaptchaToken).not.toHaveBeenCalled();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(hasRefreshCredential()).toBe(true);
  });

  it("keeps the old refresh token when the move fails", async () => {
    localStorage.setItem("refreshToken", "synthetic-legacy-refresh");
    vi.spyOn(axiosInstance, "post").mockRejectedValue(new Error("offline"));

    await expect(refreshTokenRequest()).rejects.toThrow("offline");

    expect(localStorage.getItem("refreshToken")).toBe(
      "synthetic-legacy-refresh",
    );
  });

  it("never refreshes a support (SOS) session", async () => {
    adoptRefreshCookie();
    localStorage.setItem("sosMode", "true");
    localStorage.setItem("refreshToken", "synthetic-sos-refresh");
    const post = vi.spyOn(axiosInstance, "post");

    expect(hasRefreshCredential()).toBe(false);
    await expect(refreshTokenRequest()).rejects.toThrow("No refresh token");
    expect(post).not.toHaveBeenCalled();

    dropSosRefreshToken();
    expect(localStorage.getItem("refreshToken")).toBeNull();
  });

  it("forgets the cookie session on sign-out", () => {
    adoptRefreshCookie();
    localStorage.setItem("refreshToken", "synthetic-legacy-refresh");

    clearTokens();

    expect(hasRefreshCredential()).toBe(false);
    expect(localStorage.length).toBe(0);
  });

  it.each([
    ["post", "/accounts/token/", true],
    ["post", "/accounts/token/refresh/", true],
    ["post", "/accounts/logout/", true],
    ["post", "/accounts/signup/", true],
    ["post", "/accounts/passkey/authenticate/verify/", true],
    ["post", "/accounts/2fa/verify/totp/", true],
    ["post", "/accounts/2fa/verify/recovery/", true],
    ["post", "/accounts/2fa/verify/passkey/", true],
    ["post", "/accounts/change-password/", true],
    ["post", "/accounts/accept-invitation/uid/token/", true],
    ["post", "https://api.example.com/accounts/token/", true],
    ["get", "/accounts/accept-invitation/uid/token/", false],
    ["post", "/accounts/2fa/verify/passkey/options/", false],
    ["post", "/accounts/user-info/", false],
    ["get", "/accounts/token/", false],
  ])("%s %s asks for the cookie: %s", (method, url, expected) => {
    expect(usesCookieTokenTransport({ method, url })).toBe(expected);
  });

  it("adds the header and credentials to a sign-in request only", async () => {
    const fulfilled = axiosInstance.interceptors.request.handlers.find(
      (handler) => handler.fulfilled,
    )?.fulfilled;

    const signIn = await fulfilled({
      url: endpoints.auth.login,
      method: "post",
      headers: new AxiosHeaders(),
      data: {
        email: "user@example.com",
        password: "synthetic-password",
        remember_me: true,
        recaptcha_response: "",
      },
    });
    expect(AxiosHeaders.from(signIn.headers).get(TOKEN_TRANSPORT_HEADER)).toBe(
      "cookie",
    );
    expect(signIn.withCredentials).toBe(true);

    const other = await fulfilled({
      url: endpoints.auth.me,
      method: "get",
      headers: new AxiosHeaders(),
    });
    expect(AxiosHeaders.from(other.headers).has(TOKEN_TRANSPORT_HEADER)).toBe(
      false,
    );
    expect(other.withCredentials).toBeUndefined();
  });

  // Without this header the API answers as it did for a page from before
  // one-time codes: with the session token in the address.
  it.each([
    ["Google", () => endpoints.auth.service("google")],
    ["GitHub", () => endpoints.auth.service("github")],
    ["Microsoft", () => endpoints.auth.service("microsoft")],
    ["SAML", () => endpoints.auth.ssoLogin("user@example.com")],
  ])("starts a %s sign-in as a page that redeems a code", async (_, url) => {
    const fulfilled = axiosInstance.interceptors.request.handlers.find(
      (handler) => handler.fulfilled,
    )?.fulfilled;

    const start = await fulfilled({
      url: url(),
      method: "get",
      withCredentials: true,
      headers: new AxiosHeaders(),
    });

    expect(AxiosHeaders.from(start.headers).get(TOKEN_TRANSPORT_HEADER)).toBe(
      "code",
    );
    // A header only: the API refuses a query parameter it does not know.
    expect(start.url).toBe(url());
  });

  it.each([
    ["get", "/saml2_auth/login/?provider=google", true],
    ["get", "/saml2_auth/idp-login/?email=user%40example.com", true],
    ["get", "https://api.example.com/saml2_auth/login/", true],
    [undefined, "/saml2_auth/login/?provider=google", true],
    ["post", "/saml2_auth/login/", false],
    ["get", "/saml2_auth/idp-uploads/", false],
    ["get", "/accounts/user-info/", false],
  ])("%s %s starts a provider sign-in: %s", (method, url, expected) => {
    expect(startsProviderSignIn({ method, url })).toBe(expected);
  });
});
