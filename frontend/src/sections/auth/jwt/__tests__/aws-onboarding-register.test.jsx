/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import JwtRegisterView from "../jwt-register-view";

const mocks = vi.hoisted(() => ({
  register: vi.fn(),
  login: vi.fn(),
  marketplaceRegister: vi.fn(),
  prepareAWSOnboarding: vi.fn(),
  clearAWSOnboardingAttempt: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/auth/aws-onboarding", () => ({
  prepareAWSOnboarding: mocks.prepareAWSOnboarding,
  clearAWSOnboardingAttempt: mocks.clearAWSOnboardingAttempt,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    auth: {
      service: (provider) => `/saml2_auth/login/?provider=${provider}`,
      login: "/accounts/login/",
      gcpSignUp: "/accounts/gcp-signup/",
      awsSignUp: "/accounts/aws-marketplace/signup/",
    },
  },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    login: mocks.login,
    register: mocks.register,
    marketplaceRegister: mocks.marketplaceRegister,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isSuccess: true }),
  usePostLoginPath: () => "/dashboard",
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn().mockResolvedValue("synthetic-recaptcha"),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));
vi.mock("../password-sent-view", () => ({ default: () => null }));

async function fillAndSubmit() {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Full name"), "Buyer Example");
  await user.type(
    screen.getByLabelText("Email address"),
    "buyer@acme-synthetic.test",
  );
  await user.click(
    screen.getByRole("button", { name: "Create account", exact: true }),
  );
}

describe("AWS Marketplace onboarding exchange on register page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState({}, "", "/auth/jwt/register");
  });

  it("exchanges the redirect code on load, submits the attempt, and clears it on success", async () => {
    mocks.prepareAWSOnboarding.mockResolvedValue("aws1_exchanged_attempt");
    mocks.marketplaceRegister.mockResolvedValue({
      result: { message: "Account created" },
    });

    window.history.replaceState(
      {},
      "",
      "/auth/jwt/register?onboarding_token=short-lived-code-123",
    );
    render(<JwtRegisterView />);

    await waitFor(() =>
      expect(mocks.prepareAWSOnboarding).toHaveBeenCalledWith(
        "short-lived-code-123",
      ),
    );

    await fillAndSubmit();

    await waitFor(() =>
      expect(mocks.marketplaceRegister).toHaveBeenCalledWith(
        "/accounts/aws-marketplace/signup/",
        {
          onboarding_token: "aws1_exchanged_attempt",
          email: "buyer@acme-synthetic.test",
          full_name: "Buyer Example",
        },
      ),
    );
    expect(mocks.clearAWSOnboardingAttempt).toHaveBeenCalledWith(
      "short-lived-code-123",
    );
  });

  it("keeps the attempt when signup fails so the user can retry", async () => {
    mocks.prepareAWSOnboarding.mockResolvedValue("aws1_retryable_attempt");
    mocks.marketplaceRegister.mockRejectedValueOnce({
      statusCode: 400,
      error: "An account with this email already exists",
    });

    window.history.replaceState(
      {},
      "",
      "/auth/jwt/register?onboarding_token=short-lived-code-retry",
    );
    render(<JwtRegisterView />);

    await waitFor(() =>
      expect(mocks.prepareAWSOnboarding).toHaveBeenCalledWith(
        "short-lived-code-retry",
      ),
    );

    await fillAndSubmit();

    await waitFor(() =>
      expect(mocks.marketplaceRegister).toHaveBeenCalledWith(
        "/accounts/aws-marketplace/signup/",
        expect.objectContaining({
          onboarding_token: "aws1_retryable_attempt",
        }),
      ),
    );
    expect(mocks.clearAWSOnboardingAttempt).not.toHaveBeenCalled();
  });

  it("falls back to submitting a pre-upgrade onboarding token directly when exchange refuses it", async () => {
    mocks.prepareAWSOnboarding.mockRejectedValue(
      new Error("Onboarding exchange failed"),
    );
    mocks.marketplaceRegister.mockResolvedValue({
      result: { message: "Account created" },
    });

    window.history.replaceState(
      {},
      "",
      "/auth/jwt/register?onboarding_token=legacy-direct-token-xyz",
    );
    render(<JwtRegisterView />);

    await waitFor(() =>
      expect(mocks.prepareAWSOnboarding).toHaveBeenCalledTimes(1),
    );

    await fillAndSubmit();

    await waitFor(() =>
      expect(mocks.marketplaceRegister).toHaveBeenCalledWith(
        "/accounts/aws-marketplace/signup/",
        {
          onboarding_token: "legacy-direct-token-xyz",
          email: "buyer@acme-synthetic.test",
          full_name: "Buyer Example",
        },
      ),
    );
    expect(mocks.prepareAWSOnboarding).toHaveBeenCalledTimes(1);
    expect(mocks.clearAWSOnboardingAttempt).toHaveBeenCalledWith(
      "legacy-direct-token-xyz",
    );
  });
});
