import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderWithRouter, screen, userEvent } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { trackEvent } from "src/utils/Mixpanel";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import JwtLoginView from "../jwt-login-view";
import JwtRegisterView from "../jwt-register-view";

const mocks = vi.hoisted(() => ({
  register: vi.fn(),
  marketplaceRegister: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ register: mocks.register, marketplaceRegister: mocks.marketplaceRegister }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isSuccess: true }),
  usePostLoginPath: () => "/dashboard",
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: { auth: { login: "/login/", awsSignUp: "/aws/signup/", gcpSignUp: "/gcp/signup/" } },
}));
vi.mock("src/utils/recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
  enqueueSnackbar: mocks.enqueueSnackbar,
}));
vi.mock("src/auth/aws-onboarding", () => ({
  prepareAWSOnboarding: vi.fn((code) => Promise.resolve(code)),
  clearAWSOnboardingAttempt: vi.fn(),
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

beforeEach(() => {
  vi.clearAllMocks();
  getRecaptchaToken.mockResolvedValue("fixture-token");
});

it("emits one mapped login_failed from a rejected login", async () => {
  axios.post.mockRejectedValueOnce({
    result: { error_code: "LOGIN_INVALID_CREDENTIALS" }, statusCode: 401,
  });
  const user = userEvent.setup();
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <JwtLoginView />
    </QueryClientProvider>,
    { route: "/auth/jwt/login" },
  );
  await user.type(screen.getByLabelText("Email address"), "user@example.test");
  await user.type(screen.getByLabelText("Password"), "fixture-password");
  await user.click(screen.getByRole("button", { name: "Log in" }));

  expect(await screen.findByRole("alert")).toBeVisible();
  expect(trackEvent.mock.calls.filter(([event]) => event === "login_failed")).toEqual([
    ["login_failed", { reason_code: "invalid_credentials", status_code: 401 }],
  ]);
});

const signupOutcomes = () =>
  trackEvent.mock.calls.filter(([event]) =>
    ["signup_submitted", "signup_failed"].includes(event),
  );

async function submitSignup(query = "") {
  const user = userEvent.setup();
  window.history.replaceState({}, "", `/auth/jwt/register${query}`);
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <JwtRegisterView />
    </QueryClientProvider>,
    { route: `/auth/jwt/register${query}` },
  );
  await user.type(screen.getByLabelText("Full name"), "Test User");
  await user.type(screen.getByLabelText("Email address"), "user@example.test");
  await user.click(screen.getByRole("button", { name: "Create account", exact: true }));
}

it("emits one submission and no failure on a successful email signup", async () => {
  mocks.register.mockResolvedValueOnce({ result: { message: "Registered" } });
  await submitSignup();

  expect(await screen.findByText("Set your password")).toBeVisible();
  expect(signupOutcomes()).toEqual([["signup_submitted", { method: "email" }]]);
});

it.each([
  ["email", "", null],
  ["aws_marketplace", "?onboarding_token=fixture", endpoints.auth.awsSignUp],
  ["gcp_marketplace", "?onboarding_gcp_token=fixture", endpoints.auth.gcpSignUp],
])("emits one submission and one API refusal for %s signup", async (method, query, endpoint) => {
  const error = { result: { error_code: "SIGNUP_DOMAIN_RATE_LIMITED" }, detail: "Try again later", statusCode: 429 };
  mocks.register.mockRejectedValue(error);
  mocks.marketplaceRegister.mockRejectedValue(error);
  await submitSignup(query);

  expect(await screen.findByRole("alert")).toHaveTextContent(error.detail);
  expect(mocks.register).toHaveBeenCalledTimes(endpoint ? 0 : 1);
  expect(mocks.marketplaceRegister.mock.calls.map(([url]) => url)).toEqual(endpoint ? [endpoint] : []);
  expect(signupOutcomes()).toEqual([
    ["signup_submitted", { method }],
    ["signup_failed", { reason_code: "domain_rate_limited", status_code: 429 }],
  ]);
});

it("counts the submission before requesting a reCAPTCHA token, even if it times out", async () => {
  getRecaptchaToken.mockRejectedValueOnce(new Error("timeout"));
  await submitSignup();

  expect(await screen.findByText(/Verification could not load/)).toBeVisible();
  expect(signupOutcomes()).toEqual([
    ["signup_submitted", { method: "email" }],
    ["signup_failed", { reason_code: "recaptcha_failed", status_code: 0 }],
  ]);
  expect(trackEvent.mock.invocationCallOrder[0]).toBeLessThan(getRecaptchaToken.mock.invocationCallOrder[0]);
  expect(mocks.register).not.toHaveBeenCalled();
  expect(mocks.marketplaceRegister).not.toHaveBeenCalled();
});
