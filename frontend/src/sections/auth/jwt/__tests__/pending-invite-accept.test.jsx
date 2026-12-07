/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { analyticsUrl } from "src/utils/analytics-url";
import JwtLoginView from "../jwt-login-view";
import TwoFactorVerifyView from "../two-factor-verify-view";

const UID = "user-1";
const TOKEN = "SYNTHETIC-ACCEPT-CODE-4f2e";
const KEY = "pendingInviteAccept";
const LOGIN_URL = "/accounts/token/";
const TOTP_URL = "/accounts/2fa/verify/totp/";
const ACCEPT_URL = "/accounts/organization/invite/accept/";
const PASSKEY_OPTIONS_URL = "/accounts/passkey/authenticate/options/";
const PASSKEY_VERIFY_URL = "/accounts/passkey/authenticate/verify/";
const LINK_PATH = `/auth/jwt/invitation/accept/${UID}/${TOKEN}`;
const AFTER_SIGN_IN = "/dashboard/develop";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  login: vi.fn(),
  enqueueSnackbar: vi.fn(),
  auth: { authenticated: false },
  webauthn: { supported: false },
  startAuthentication: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    auth: { login: "/accounts/token/" },
    invite: {
      accept_invitation: (uid, token) =>
        `/accounts/accept-invitation/${uid}/${token}/`,
      acceptWithToken: () => "/accounts/organization/invite/accept/",
    },
    passkey: {
      authenticateOptions: "/accounts/passkey/authenticate/options/",
      authenticateVerify: "/accounts/passkey/authenticate/verify/",
    },
    twoFactor: {
      verify: {
        totp: "/accounts/2fa/verify/totp/",
        recovery: "/accounts/2fa/verify/recovery/",
        passkeyOptions: "/accounts/2fa/verify/passkey/options/",
        passkey: "/accounts/2fa/verify/passkey/",
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    login: mocks.login,
    authenticated: mocks.auth.authenticated,
  }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  setRefreshToken: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(async () => "recaptcha-answer"),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), warn: vi.fn(), debug: vi.fn() },
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => mocks.webauthn.supported,
  startAuthentication: mocks.startAuthentication,
}));
vi.mock("src/routes/components", async () => {
  const { forwardRef } = await import("react");
  return {
    RouterLink: forwardRef(function MockRouterLink({ children }, ref) {
      return <a ref={ref}>{children}</a>;
    }),
  };
});
// Keep the form and its validation real, without unrelated field widgets.
vi.mock("src/components/hook-form", async () => {
  const rhf = await import("react-hook-form");
  function MockFormProvider({ children, onSubmit, methods }) {
    return (
      <rhf.FormProvider {...methods}>
        <form onSubmit={onSubmit}>{children}</form>
      </rhf.FormProvider>
    );
  }
  function MockTextField({ name, label, placeholder, type }) {
    const { control } = rhf.useFormContext();
    return (
      <rhf.Controller
        name={name}
        control={control}
        render={({ field }) => (
          <label>
            {label}
            <input {...field} placeholder={placeholder} type={type} />
          </label>
        )}
      />
    );
  }
  return { default: MockFormProvider, RHFTextField: MockTextField };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/FormCheckboxField", () => ({
  FormCheckboxField: () => null,
}));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));

function renderAt(path) {
  window.history.replaceState(null, "", path);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/auth/jwt/invitation/accept/:uuid/:token"
          element={<JwtLoginView />}
        />
        <Route path="/auth/jwt/login" element={<JwtLoginView />} />
        <Route path="/auth/jwt/two-factor" element={<TwoFactorVerifyView />} />
        <Route path="*" element={<div>Signed in</div>} />
      </Routes>
    </QueryClientProvider>,
  );
}

const signInRequired = {
  status: false,
  statusCode: 403,
  code: "sign_in_required",
  message: "Sign in to accept this invitation.",
  result: "Sign in to accept this invitation.",
};

const refused = {
  status: false,
  statusCode: 400,
  code: "bad_request",
  message: "This invitation cannot be accepted.",
  result: "This invitation cannot be accepted.",
};

const acceptCalls = () =>
  mocks.post.mock.calls.filter(([url]) => url === ACCEPT_URL);

const SESSION = { access: "access-1", refresh: "r-1" };

function answerPosts(acceptAnswer, loginAnswer = async () => SESSION) {
  mocks.post.mockImplementation(async (url, body) => {
    if (url === LOGIN_URL) {
      return { status: 200, data: await loginAnswer(body) };
    }
    if (url === TOTP_URL || url === PASSKEY_VERIFY_URL) {
      return { status: 200, data: SESSION };
    }
    if (url === PASSKEY_OPTIONS_URL) {
      return { status: 200, data: { challenge: "c-1", session_id: "s-1" } };
    }
    if (url === ACCEPT_URL) return acceptAnswer();
    throw new Error(`Unexpected request: ${url}`);
  });
}

const loginBodies = () =>
  mocks.post.mock.calls
    .filter(([url]) => url === LOGIN_URL)
    .map(([, body]) => body);

const noAccept = () => Promise.reject(new Error("No accept expected"));

function expectNoTokenInAddress() {
  expect(window.location.href).not.toContain(TOKEN);
  expect(JSON.stringify(window.history.state ?? null)).not.toContain(TOKEN);
}

async function signInWithPassword(user) {
  await user.type(screen.getByPlaceholderText("Enter email ID"), "a@b.test");
  await user.type(screen.getByPlaceholderText("Enter password"), "pass-1");
  await user.click(screen.getByRole("button", { name: "Continue" }));
}

describe("accepting an emailed invite as an active account", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockReset();
    mocks.post.mockReset();
    mocks.login.mockResolvedValue(undefined);
    mocks.auth.authenticated = false;
    mocks.webauthn.supported = false;
    mocks.startAuthentication.mockResolvedValue({ id: "credential-1" });
    sessionStorage.clear();
    localStorage.clear();
  });

  it("keeps the accept and goes to sign-in, with no password form", async () => {
    mocks.get.mockRejectedValue(signInRequired);
    renderAt(LINK_PATH);

    await waitFor(() =>
      expect(window.location.pathname).toBe("/auth/jwt/login"),
    );
    expect(mocks.get).toHaveBeenCalledWith(
      `/accounts/accept-invitation/${UID}/${TOKEN}/`,
    );
    expect(JSON.parse(sessionStorage.getItem(KEY))).toEqual({
      uuid: UID,
      token: TOKEN,
    });
    expect(
      await screen.findByText("Sign in to accept this invitation."),
    ).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Enter email ID")).toBeInTheDocument();
    expect(screen.queryByText(/set your password/i)).not.toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expectNoTokenInAddress();
  });

  it("sends the kept token with the password sign-in, then clears it", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    answerPosts(noAccept, async () => ({ ...SESSION, org_name: "Acme Labs" }));
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");
    expect(
      screen.getByText("Sign in to accept this invitation."),
    ).toBeInTheDocument();

    await signInWithPassword(user);

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    // The server accepts it with the sign-in; no second request carries it.
    expect(loginBodies()).toEqual([
      expect.objectContaining({ invite_token: TOKEN }),
    ]);
    expect(acceptCalls()).toEqual([]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "You have joined Acme Labs.",
      { variant: "success" },
    );
    expectNoTokenInAddress();
  });

  it("lands an account with no organization in the one its kept invite joins", async () => {
    // Without the invite the server would answer requires_org_setup; with
    // it, accepted before that decision, the session opens in the org.
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    answerPosts(noAccept, async (body) =>
      body?.invite_token === TOKEN
        ? { ...SESSION, org_name: "Acme Labs" }
        : { ...SESSION, requires_org_setup: true },
    );
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await signInWithPassword(user);

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(window.location.pathname).not.toBe("/auth/jwt/org-removed");
    expect(mocks.login).toHaveBeenCalledTimes(1);
    expect(acceptCalls()).toEqual([]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "You have joined Acme Labs.",
      { variant: "success" },
    );
  });

  it("shows the neutral refusal when the sign-in accepted nothing", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    answerPosts(noAccept);
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await signInWithPassword(user);

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(loginBodies()).toHaveLength(1);
    expect(acceptCalls()).toEqual([]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "This invitation cannot be accepted.",
      { variant: "error" },
    );
    expect(screen.queryByText(/login failed/i)).not.toBeInTheDocument();
  });

  it("goes to org setup, the token cleared, when a refused invite leaves no org", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    answerPosts(noAccept, async () => ({
      ...SESSION,
      requires_org_setup: true,
    }));
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await signInWithPassword(user);

    await waitFor(() =>
      expect(window.location.pathname).toBe("/auth/jwt/org-removed"),
    );
    expect(acceptCalls()).toEqual([]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "This invitation cannot be accepted.",
      { variant: "error" },
    );
  });

  it("keeps the token when the sign-in itself fails", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    mocks.post.mockImplementation((url) =>
      url === LOGIN_URL
        ? Promise.reject({ statusCode: 502, message: "Bad gateway" })
        : Promise.reject(new Error(`Unexpected request: ${url}`)),
    );
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await signInWithPassword(user);

    await waitFor(() => expect(loginBodies()).toHaveLength(1));
    expect(window.location.pathname).toBe("/auth/jwt/login");
    expect(acceptCalls()).toEqual([]);
    expect(JSON.parse(sessionStorage.getItem(KEY))).toEqual({
      uuid: UID,
      token: TOKEN,
    });
  });

  it("keeps the token for after a second-factor step", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    answerPosts(noAccept, async () => ({
      requires_two_factor: true,
      challenge_token: "challenge-0123456789",
      methods: ["totp"],
    }));
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await signInWithPassword(user);

    await waitFor(() =>
      expect(window.location.pathname).toBe("/auth/jwt/two-factor"),
    );
    expect(JSON.parse(sessionStorage.getItem(KEY))).toEqual({
      uuid: UID,
      token: TOKEN,
    });
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expectNoTokenInAddress();
  });

  it("sends nothing after sign-in when no accept is kept", async () => {
    answerPosts(noAccept);
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");
    expect(
      screen.queryByText("Sign in to accept this invitation."),
    ).not.toBeInTheDocument();

    await signInWithPassword(user);

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(loginBodies()).toEqual([
      expect.not.objectContaining({ invite_token: expect.anything() }),
    ]);
    expect(acceptCalls()).toEqual([]);
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("sends the kept token after the second factor", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    sessionStorage.setItem(
      "2fa_challenge",
      JSON.stringify({
        challengeToken: "challenge-0123456789",
        methods: ["totp"],
      }),
    );
    answerPosts(async () => ({
      status: 200,
      data: { status: true, result: { message: "Invitation accepted." } },
    }));
    const user = userEvent.setup();
    renderAt("/auth/jwt/two-factor");

    await user.type(
      screen.getByPlaceholderText("Enter 6-digit code"),
      "123456",
    );
    await user.click(screen.getByRole("button", { name: "Verify" }));

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(mocks.post.mock.calls.map(([url]) => url)).toEqual([
      TOTP_URL,
      ACCEPT_URL,
    ]);
    expect(acceptCalls()).toEqual([[ACCEPT_URL, { token: TOKEN }]]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expectNoTokenInAddress();
  });

  it("sends the kept token after a passkey sign-in", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    mocks.webauthn.supported = true;
    answerPosts(async () => ({
      status: 200,
      data: { status: true, result: { org_name: "Acme Labs" } },
    }));
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await user.click(
      screen.getByRole("button", { name: "Sign in with Passkey" }),
    );

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(mocks.post.mock.calls.map(([url]) => url)).toEqual([
      PASSKEY_OPTIONS_URL,
      PASSKEY_VERIFY_URL,
      ACCEPT_URL,
    ]);
    expect(mocks.login).toHaveBeenCalledTimes(1);
    expect(acceptCalls()).toEqual([[ACCEPT_URL, { token: TOKEN }]]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "You have joined Acme Labs.",
      { variant: "success" },
    );
    expectNoTokenInAddress();
  });

  it("shows the neutral refusal when a passkey session's accept is refused", async () => {
    sessionStorage.setItem(KEY, JSON.stringify({ uuid: UID, token: TOKEN }));
    mocks.webauthn.supported = true;
    answerPosts(() => Promise.reject(refused));
    const user = userEvent.setup();
    renderAt("/auth/jwt/login");

    await user.click(
      screen.getByRole("button", { name: "Sign in with Passkey" }),
    );

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(acceptCalls()).toHaveLength(1);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "This invitation cannot be accepted.",
      { variant: "error" },
    );
  });

  it("accepts at once when this account is signed in already", async () => {
    mocks.auth.authenticated = true;
    mocks.get.mockRejectedValue(signInRequired);
    answerPosts(async () => ({
      status: 200,
      data: { status: true, result: { message: "Invitation accepted." } },
    }));
    renderAt(LINK_PATH);

    await waitFor(() => expect(window.location.pathname).toBe(AFTER_SIGN_IN));
    expect(acceptCalls()).toEqual([[ACCEPT_URL, { token: TOKEN }]]);
    expect(sessionStorage.getItem(KEY)).toBeNull();
    expectNoTokenInAddress();
  });

  it("reports the link page to analytics without the token", () => {
    expect(analyticsUrl(`https://app.example.test${LINK_PATH}`)).toBe(
      "https://app.example.test/auth/jwt/invitation/accept/:uuid/:token",
    );
  });
});
