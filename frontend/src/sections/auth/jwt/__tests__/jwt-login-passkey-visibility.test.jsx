/* eslint-disable react/prop-types */
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render as rtlRender, screen } from "@testing-library/react";
import JwtLoginView from "../jwt-login-view";

const mocks = vi.hoisted(() => ({
  mode: { isOSS: true, isCloud: false, isSuccess: true },
  webauthn: true,
}));

vi.mock("src/routes/hooks", async () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useParams: (await import("react-router-dom")).useParams,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: vi.fn() }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  setRefreshToken: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    auth: { login: "/login", service: () => "" },
    passkey: { authenticateOptions: "/options", authenticateVerify: "/verify" },
    invite: { accept_invitation: () => "/invite" },
  },
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn().mockResolvedValue("token"),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mocks.mode,
  usePostLoginPath: () => "/dashboard/get-started",
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => mocks.webauthn,
  startAuthentication: vi.fn(),
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/sections/auth/signal/use-signal-canvas", () => ({
  default: () => ({ current: null }),
}));

function renderLogin() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return rtlRender(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/auth/jwt/login"]}>
        <Routes>
          <Route path="/auth/jwt/login" element={<JwtLoginView />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const passkeyButton = () =>
  screen.queryByRole("button", { name: /Sign in with Passkey/i });
const ssoButton = () =>
  screen.queryByRole("button", { name: /Continue with SSO\/SAML/i });

beforeEach(() => {
  mocks.mode = { isOSS: true, isCloud: false, isSuccess: true };
  mocks.webauthn = true;
});

afterEach(() => {
  cleanup();
});

describe("JwtLoginView passkey sign-in visibility", () => {
  it("shows Sign in with Passkey on a self-hosted (OSS) install", () => {
    renderLogin();
    expect(passkeyButton()).toBeInTheDocument();
    // Social and SSO sign-in stay hidden on OSS.
    expect(ssoButton()).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with Google/i }),
    ).not.toBeInTheDocument();
  });

  it("hides Sign in with Passkey when the browser has no WebAuthn", () => {
    mocks.webauthn = false;
    renderLogin();
    expect(passkeyButton()).not.toBeInTheDocument();
    expect(ssoButton()).not.toBeInTheDocument();
  });

  it("keeps passkey and SSO sign-in on non-OSS installs", () => {
    mocks.mode = { isOSS: false, isCloud: false, isSuccess: true };
    renderLogin();
    expect(passkeyButton()).toBeInTheDocument();
    expect(ssoButton()).toBeInTheDocument();
  });
});
