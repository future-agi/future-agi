import React, { StrictMode, useContext } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";
import { readAuthRedirectParams } from "src/auth/auth-url-intake";
import { SS_KEY_ORG_ID, SS_KEY_USER_ID, SS_KEY_WORKSPACE_ID } from "src/utils/sessionKeys";

const { get, rawGet, rawPost, setSession } = vi.hoisted(() => ({
  get: vi.fn(),
  rawGet: vi.fn(),
  rawPost: vi.fn(),
  setSession: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get, post: vi.fn(), defaults: { headers: { common: {} } } },
  endpoints: {
    auth: {
      me: "/accounts/user-info/",
      refreshToken: "/accounts/token/refresh/",
    },
  },
}));
vi.mock("axios", () => ({ default: { get: rawGet, post: rawPost } }));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(async () => "synthetic-recaptcha"),
}));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost" }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/auth/aws-onboarding", () => ({ clearAWSOnboardingAttempt: vi.fn() }));
vi.mock("../utils", () => ({
  setSession, clearTokens: vi.fn(), setRefreshToken: vi.fn(), setRememberMe: vi.fn(),
}));
vi.mock("src/utils/Mixpanel", () => ({ identifyUser: vi.fn(), resetUser: vi.fn() }));
vi.mock("src/utils/PostHog", () => ({ identifyPostHogUser: vi.fn(), resetPostHogUser: vi.fn() }));
vi.mock("@sentry/react", () => ({ setUser: vi.fn() }));
vi.mock("src/utils/logger", () => ({ default: { info: vi.fn(), warn: vi.fn(), error: vi.fn() } }));
vi.mock("src/sections/falcon-ai/store/useFalconStore", () => ({
  default: { getState: () => ({ resetAll: vi.fn() }) },
}));
vi.mock("src/sections/omega/code/keyStore", () => ({ forgetKey: vi.fn() }));
vi.mock("src/utils/auth/clearStores", () => ({ resetAllUserStores: vi.fn() }));

const PASSWORD_TOKEN = "synthetic-password-session";
const RENEWED_TOKEN = "synthetic-renewed-session";
const REFRESH_TOKEN = "synthetic-remember-me-refresh";
const user = { id: "synthetic-user", organization: { id: "synthetic-org" } };

function captureRedirect(params, pathname = window.location.pathname) {
  const handoff = { pathname, params: new URLSearchParams(params) };
  Object.defineProperty(window, "__faiAuthRedirect", {
    configurable: true, enumerable: false, value: handoff,
  });
  return handoff;
}

function unauthorized() {
  return Object.assign(new Error("Request failed with status code 401"), {
    response: { status: 401, data: {} },
    config: { url: "http://localhost/accounts/user-info/" },
  });
}

function renderProvider(strict = false) {
  const queryClient = new QueryClient();
  let auth;
  function Capture() {
    auth = useContext(AuthContext);
    return null;
  }
  const tree = (
    <QueryClientProvider client={queryClient}>
      <AuthProvider><Capture /></AuthProvider>
    </QueryClientProvider>
  );
  const view = render(strict ? <StrictMode>{tree}</StrictMode> : tree);
  return { ...view, getAuth: () => auth };
}

describe("AuthProvider SAML handoff initialization", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    delete window.__faiAuthRedirect;
    window.history.replaceState(null, "", "/dashboard/develop");
    get.mockResolvedValue({ data: user });
    rawGet.mockResolvedValue({ data: user });
    rawPost.mockRejectedValue(new Error("unexpected refresh"));
  });

  afterEach(() => {
    cleanup();
    delete window.__faiAuthRedirect;
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  // fi-sec SSO-CSRF-2: a captured SAML code no longer hides a live session.
  // It is checked by the raw client, so AuthGuard sees this browser is signed
  // in and only spends the code; the intake stays for the guard.
  it.each([false, true])(
    "hydrates a live session beside a captured SAML code through the raw client (StrictMode=%s)",
    async (strict) => {
      localStorage.setItem("accessToken", PASSWORD_TOKEN);
      sessionStorage.setItem(SS_KEY_ORG_ID, user.organization.id);
      sessionStorage.setItem(
        SS_KEY_WORKSPACE_ID,
        "synthetic-current-workspace",
      );
      const handoff = captureRedirect("code=synthetic-handoff&kind=saml");
      expect(window.location.search).toBe("");
      const { getAuth } = renderProvider(strict);

      await waitFor(() => expect(getAuth().authenticated).toBe(true));
      expect(get).not.toHaveBeenCalled();
      expect(rawGet).toHaveBeenCalledWith(
        "http://localhost/accounts/user-info/",
        {
          headers: {
            Authorization: `Bearer ${PASSWORD_TOKEN}`,
            "X-Organization-Id": user.organization.id,
            "X-Workspace-Id": null,
          },
        },
      );
      expect(setSession).toHaveBeenCalledWith(
        PASSWORD_TOKEN,
        user.organization.id,
      );
      expect(getAuth().user).toEqual({ ...user, accessToken: PASSWORD_TOKEN });
      expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBe(user.id);
      expect(sessionStorage.getItem(SS_KEY_WORKSPACE_ID)).toBe(
        "synthetic-current-workspace",
      );
      expect(localStorage.getItem("accessToken")).toBe(PASSWORD_TOKEN);
      // AuthGuard still finds the code; the provider never consumes its intake.
      expect(window.__faiAuthRedirect).toBe(handoff);
      expect(readAuthRedirectParams().get("code")).toBe("synthetic-handoff");
      expect(handoff.params.get("kind")).toBe("saml");
    },
  );

  // A SAML session keeps no refresh token, so the app client would answer its
  // 401 with a full redirect to sign-in and lose the code. The raw client lets
  // the browser end signed out with the code still there for AuthGuard.
  it("ends signed out beside a captured SAML code when the stored session is dead", async () => {
    localStorage.setItem("accessToken", PASSWORD_TOKEN);
    rawGet.mockRejectedValue(unauthorized());
    const handoff = captureRedirect("code=synthetic-handoff&kind=saml");
    const { getAuth } = renderProvider();

    await waitFor(() => expect(getAuth().loading).toBe(false));
    expect(rawGet).toHaveBeenCalledTimes(1);
    expect(get).not.toHaveBeenCalled();
    expect(setSession).toHaveBeenCalledWith(null);
    expect(getAuth().user).toBeNull();
    expect(getAuth().unauthenticated).toBe(true);
    expect(window.__faiAuthRedirect).toBe(handoff);
    expect(readAuthRedirectParams().get("code")).toBe("synthetic-handoff");
  });

  // fi-sec SSO-CSRF-2: a remember-me session whose access token expired is
  // still signed in (the app client would renew it on its first 401), so it is
  // renewed here too and the guard only spends the SAML code.
  it.each([false, true])(
    "renews an expired remember-me session beside a captured SAML code (StrictMode=%s)",
    async (strict) => {
      localStorage.setItem("accessToken", PASSWORD_TOKEN);
      localStorage.setItem("refreshToken", REFRESH_TOKEN);
      localStorage.setItem("rememberMe", "true");
      sessionStorage.setItem(SS_KEY_ORG_ID, user.organization.id);
      rawGet.mockImplementation(async (_url, config) => {
        if (config.headers.Authorization === `Bearer ${RENEWED_TOKEN}`) {
          return { data: user };
        }
        throw unauthorized();
      });
      rawPost.mockResolvedValue({ data: { access: RENEWED_TOKEN } });
      const handoff = captureRedirect("code=synthetic-handoff&kind=saml");
      const { getAuth } = renderProvider(strict);

      await waitFor(() => expect(getAuth().authenticated).toBe(true));
      expect(get).not.toHaveBeenCalled();
      expect(rawPost).toHaveBeenCalledTimes(1);
      expect(rawPost).toHaveBeenCalledWith(
        "http://localhost/accounts/token/refresh/",
        { refresh: REFRESH_TOKEN, recaptcha_response: "synthetic-recaptcha" },
        { headers: { "Content-Type": "application/json" } },
      );
      expect(rawGet).toHaveBeenLastCalledWith(
        "http://localhost/accounts/user-info/",
        {
          headers: {
            Authorization: `Bearer ${RENEWED_TOKEN}`,
            "X-Organization-Id": user.organization.id,
            "X-Workspace-Id": null,
          },
        },
      );
      expect(setSession).not.toHaveBeenCalledWith(null);
      expect(setSession).toHaveBeenCalledWith(
        RENEWED_TOKEN,
        user.organization.id,
      );
      expect(getAuth().user).toEqual({ ...user, accessToken: RENEWED_TOKEN });
      expect(localStorage.getItem("accessToken")).toBe(RENEWED_TOKEN);
      expect(localStorage.getItem("refreshToken")).toBe(REFRESH_TOKEN);
      expect(window.__faiAuthRedirect).toBe(handoff);
      expect(readAuthRedirectParams().get("code")).toBe("synthetic-handoff");
    },
  );

  it.each([
    [
      "the refresh is refused",
      "true",
      () =>
        rawPost.mockRejectedValue(
          Object.assign(new Error("refused"), {
            response: { status: 400, data: {} },
          }),
        ),
    ],
    [
      "the refresh answers without a session",
      "true",
      () => rawPost.mockResolvedValue({ data: {} }),
    ],
    ["remember-me is off", "false", () => {}],
  ])(
    "ends signed out beside a captured SAML code when %s",
    async (_label, rememberMe, respond) => {
      localStorage.setItem("accessToken", PASSWORD_TOKEN);
      localStorage.setItem("refreshToken", REFRESH_TOKEN);
      localStorage.setItem("rememberMe", rememberMe);
      rawGet.mockRejectedValue(unauthorized());
      respond();
      const handoff = captureRedirect("code=synthetic-handoff&kind=saml");
      const { getAuth } = renderProvider();

      await waitFor(() => expect(getAuth().loading).toBe(false));
      expect(rawGet).toHaveBeenCalledTimes(1);
      expect(get).not.toHaveBeenCalled();
      expect(rawPost).toHaveBeenCalledTimes(rememberMe === "true" ? 1 : 0);
      expect(setSession).toHaveBeenCalledWith(null);
      expect(getAuth().unauthenticated).toBe(true);
      expect(window.__faiAuthRedirect).toBe(handoff);
      expect(readAuthRedirectParams().get("code")).toBe("synthetic-handoff");
    },
  );

  it.each([
    ["ordinary session", ""],
    ["non-SAML handoff", "code=synthetic-handoff&kind=sso"],
    ["marketplace handoff", "code=synthetic-handoff&kind=aws_marketplace"],
    ["SAML kind without code", "kind=saml"],
    ["code without kind", "code=synthetic-handoff"],
  ])("preserves initialization for %s", async (_label, params) => {
    localStorage.setItem("accessToken", PASSWORD_TOKEN);
    if (params) captureRedirect(params);
    const { getAuth } = renderProvider();

    await waitFor(() => expect(getAuth().authenticated).toBe(true));
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith("/accounts/user-info/", expect.objectContaining({
      headers: expect.objectContaining({ Authorization: `Bearer ${PASSWORD_TOKEN}` }),
    }));
    expect(setSession).toHaveBeenCalledWith(PASSWORD_TOKEN, user.organization.id);
    expect(getAuth().user).toEqual({ ...user, accessToken: PASSWORD_TOKEN });
    expect(getAuth().loading).toBe(false);
  });

  it("ignores captured SAML for a different pathname", async () => {
    localStorage.setItem("accessToken", PASSWORD_TOKEN);
    captureRedirect("code=synthetic-handoff&kind=saml", "/another-path");
    const { getAuth } = renderProvider();
    await waitFor(() => expect(getAuth().authenticated).toBe(true));
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("initializes the redeemed session after the handoff ends", async () => {
    localStorage.setItem("accessToken", PASSWORD_TOKEN);
    rawGet.mockRejectedValueOnce(unauthorized());
    captureRedirect("code=synthetic-handoff&kind=saml");
    const first = renderProvider();
    await waitFor(() => expect(first.getAuth().loading).toBe(false));
    expect(first.getAuth().unauthenticated).toBe(true);
    expect(get).not.toHaveBeenCalled();
    first.unmount();
    readAuthRedirectParams().clear();
    localStorage.setItem("accessToken", "synthetic-saml-session");
    const second = renderProvider();
    await waitFor(() => expect(second.getAuth().authenticated).toBe(true));
    expect(get).toHaveBeenCalledTimes(1);
    expect(setSession).toHaveBeenCalledWith("synthetic-saml-session", user.organization.id);
  });

  it("preserves ordinary signed-out initialization and password login", async () => {
    const { getAuth } = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));
    expect(getAuth().unauthenticated).toBe(true);
    expect(get).not.toHaveBeenCalled();
    await act(() => getAuth().login({ status: 200, data: { access: PASSWORD_TOKEN } }));
    expect(rawGet).toHaveBeenCalledWith("http://localhost/accounts/user-info/", {
      headers: { Authorization: `Bearer ${PASSWORD_TOKEN}`, "X-Organization-Id": null, "X-Workspace-Id": null },
    });
    expect(getAuth().authenticated).toBe(true);
    expect(setSession).toHaveBeenCalledWith(PASSWORD_TOKEN, user.organization.id);
  });
});
