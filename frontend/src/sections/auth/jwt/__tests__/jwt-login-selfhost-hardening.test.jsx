import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";

const mocks = vi.hoisted(() => ({
  deployment: {
    isOSS: true,
    isCloud: false,
    isEE: false,
    isSuccess: true,
    signupEnabled: false,
    passkeyEnabled: true,
  },
  webAuthnSupported: true,
}));

vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => mocks.webAuthnSupported,
  startAuthentication: vi.fn(),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mocks.deployment,
  usePostLoginPath: () => "/dashboard/getstarted",
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    login: vi.fn(),
    register: vi.fn(),
    marketplaceRegister: vi.fn(),
  }),
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useParams: () => ({}),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {
    loginClicked: "loginClicked",
    forgotPasswordClicked: "forgotPasswordClicked",
    ssoLoginClicked: "ssoLoginClicked",
    signupSubmitFailed: "signupSubmitFailed",
  },
  PropertyName: { click: "click", status: "status", mode: "mode" },
}));

vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(async () => ""),
}));

vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn(), warn: vi.fn() },
}));

function renderWithRouter(ui, initialEntry = "/auth/jwt/login") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialEntry]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Standalone login & signup hardening (OME-1713 & OME-1714)", () => {
  beforeEach(() => {
    mocks.webAuthnSupported = true;
    mocks.deployment = {
      isOSS: true,
      isCloud: false,
      isEE: false,
      isSuccess: true,
      signupEnabled: false,
      passkeyEnabled: true,
    };
  });

  it("shows Sign in with Passkey on Standalone/OSS while keeping social buttons hidden", async () => {
    const { default: JwtLoginView } = await import("../jwt-login-view");
    renderWithRouter(<JwtLoginView />);

    expect(screen.getByText("Sign in with Passkey")).toBeInTheDocument();
    expect(screen.queryByText("Continue with Google")).not.toBeInTheDocument();
    expect(screen.queryByText("Continue with Github")).not.toBeInTheDocument();
  });

  it("hides Sign up link on login and shows invite-only notice on register when signupEnabled is false", async () => {
    const { default: JwtLoginView } = await import("../jwt-login-view");
    const { default: JwtRegisterView } = await import("../jwt-register-view");

    const { unmount } = renderWithRouter(<JwtLoginView />);
    expect(screen.queryByText("Sign up")).not.toBeInTheDocument();
    unmount();

    renderWithRouter(<JwtRegisterView />, "/auth/jwt/register");
    expect(
      screen.getByText(/Public sign-up is disabled on this instance/i),
    ).toBeInTheDocument();
  });

  it("shows Sign up link on Standalone when signupEnabled is true (before first owner or admin override)", async () => {
    mocks.deployment.signupEnabled = true;
    const { default: JwtLoginView } = await import("../jwt-login-view");
    renderWithRouter(<JwtLoginView />);

    expect(screen.getByText("Sign up")).toBeInTheDocument();
  });

  it("hides Passkey button when passkeyEnabled is false on Standalone", async () => {
    mocks.deployment.passkeyEnabled = false;
    const { default: JwtLoginView } = await import("../jwt-login-view");
    renderWithRouter(<JwtLoginView />);

    expect(screen.queryByText("Sign in with Passkey")).not.toBeInTheDocument();
  });
});
