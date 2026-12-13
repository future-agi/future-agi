import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { Events } from "src/utils/Mixpanel";
import JwtRegisterView from "../jwt-register-view";

const NAME = "Synthetic Signup 7c1d";
const WORK_EMAIL = "synthetic_signup_7c1d@acme-synthetic.test";
const PERSONAL_EMAIL = "synthetic_signup_7c1d@gmail.com";
const WORK_EMAIL_SERVER_MESSAGE =
  "Please sign up with your work email address.";

const mocks = vi.hoisted(() => ({
  capture: vi.fn(),
  enqueueSnackbar: vi.fn(),
  register: vi.fn(),
  getRecaptchaToken: vi.fn(),
}));

vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  trackPostHogEvent: mocks.capture,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    auth: {
      service: (provider) => `/saml2_auth/login/?provider=${provider}`,
      login: "/accounts/login/",
      gcpSignUp: "/accounts/gcp-signup/",
      awsSignUp: "/accounts/aws-signup/",
    },
  },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    login: vi.fn(),
    register: mocks.register,
    marketplaceRegister: vi.fn(),
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isSuccess: true }),
  usePostLoginPath: () => "/dashboard",
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: mocks.getRecaptchaToken,
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const failureEvents = () =>
  mocks.capture.mock.calls.filter(
    ([eventName]) => eventName === Events.signupSubmitFailed,
  );

const fillAndSubmit = async (user, email) => {
  render(<JwtRegisterView />);
  await user.type(screen.getByLabelText("Full name"), NAME);
  await user.type(screen.getByLabelText("Work email"), email);
  const continueButton = screen.getByRole("button", { name: "Create account" });
  await user.click(continueButton);
  return continueButton;
};

const expectNoPersonalData = () => {
  const sent = JSON.stringify(mocks.capture.mock.calls);
  expect(sent).not.toContain(NAME);
  expect(sent).not.toContain(WORK_EMAIL);
  expect(sent).not.toContain(PERSONAL_EMAIL);
};

describe("email sign-up feedback", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    window.history.replaceState({}, "", "/auth/jwt/register");
    mocks.getRecaptchaToken.mockResolvedValue("synthetic-recaptcha");
  });

  it("shows progress while reCAPTCHA loads and an inline retry when it fails", async () => {
    const user = userEvent.setup();
    const recaptcha = deferred();
    mocks.getRecaptchaToken.mockReturnValueOnce(recaptcha.promise);

    const continueButton = await fillAndSubmit(user, WORK_EMAIL);

    await waitFor(() => expect(continueButton).toBeDisabled());
    expect(mocks.register).not.toHaveBeenCalled();

    recaptcha.reject(new Error("recaptcha-not-ready"));

    expect(
      await screen.findByText(/Verification could not load/),
    ).toBeInTheDocument();
    await waitFor(() => expect(continueButton).toBeEnabled());
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expect(failureEvents()).toEqual([
      [Events.signupSubmitFailed, { reason: "recaptcha_failed" }],
    ]);

    // Retry: reCAPTCHA now answers and the server fails.
    mocks.register.mockRejectedValueOnce({
      statusCode: 500,
      error: "Synthetic server failure",
    });
    await user.click(screen.getByRole("button", { name: "Try again" }));

    await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(failureEvents().at(-1)).toEqual([
        Events.signupSubmitFailed,
        { reason: "server_error", status: 500 },
      ]),
    );
    expect(
      screen.queryByText(/Verification could not load/),
    ).not.toBeInTheDocument();
    expectNoPersonalData();
  });

  it("shows the inline retry when the server rejects the reCAPTCHA token", async () => {
    const user = userEvent.setup();
    mocks.register.mockRejectedValueOnce({
      statusCode: 400,
      error: "reCAPTCHA verification failed",
      result: "reCAPTCHA verification failed",
    });

    await fillAndSubmit(user, WORK_EMAIL);

    expect(
      await screen.findByText(/Verification could not load/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    expect(failureEvents()).toEqual([
      [Events.signupSubmitFailed, { reason: "recaptcha_failed" }],
    ]);
    expectNoPersonalData();
  });

  it("explains a personal address next to the field without calling the server", async () => {
    const user = userEvent.setup();

    await fillAndSubmit(user, PERSONAL_EMAIL);

    expect(
      await screen.findByText("Please sign up with your work email address"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Personal addresses such as Gmail or Outlook/),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Contact us" })).toHaveAttribute(
      "href",
      "https://futureagi.com/contact-us",
    );
    expect(mocks.getRecaptchaToken).not.toHaveBeenCalled();
    expect(mocks.register).not.toHaveBeenCalled();
    expect(failureEvents()).toEqual([
      [Events.signupSubmitFailed, { reason: "work_email_required" }],
    ]);
    expectNoPersonalData();
  });

  it("treats the server's work-email refusal the same way", async () => {
    const user = userEvent.setup();
    mocks.register.mockRejectedValueOnce({
      statusCode: 400,
      result: {
        error: WORK_EMAIL_SERVER_MESSAGE,
        error_code: "SIGNUP_VALIDATION_FAILED",
        field_errors: { email: [WORK_EMAIL_SERVER_MESSAGE] },
      },
    });

    await fillAndSubmit(user, WORK_EMAIL);

    expect(
      await screen.findByText(WORK_EMAIL_SERVER_MESSAGE),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Personal addresses such as Gmail or Outlook/),
    ).toBeInTheDocument();
    expect(failureEvents()).toEqual([
      [Events.signupSubmitFailed, { reason: "work_email_required" }],
    ]);
    expectNoPersonalData();
  });

  it("shows a network error banner and records network_error on transport failures", async () => {
    const user = userEvent.setup();
    // Exact shape rejected by axiosInstance response interceptor on network errors.
    mocks.register.mockRejectedValueOnce({
      message: "Network Error",
      statusCode: undefined,
      transportCode: "ERR_NETWORK",
    });

    await fillAndSubmit(user, WORK_EMAIL);

    expect(
      await screen.findByText(/Unable to reach the server/i),
    ).toBeInTheDocument();
    expect(failureEvents()).toEqual([
      [Events.signupSubmitFailed, { reason: "network_error" }],
    ]);
    expectNoPersonalData();
  });

  it("maps standard 400 serializer details onto the matching form field", async () => {
    const user = userEvent.setup();
    // Exact shape produced by build_error_envelope for @validated_api_request 400s.
    mocks.register.mockRejectedValueOnce({
      statusCode: 400,
      code: "invalid",
      details: { email: ["Enter a valid email address."] },
    });

    await fillAndSubmit(user, WORK_EMAIL);

    expect(
      await screen.findByText("Enter a valid email address."),
    ).toBeInTheDocument();
    expect(failureEvents()).toEqual([
      [
        Events.signupSubmitFailed,
        { reason: "validation_error", field: "email" },
      ],
    ]);
    expectNoPersonalData();
  });

  it("rejects whitespace-only full names in the browser and tracks validation_error", async () => {
    const user = userEvent.setup();
    render(<JwtRegisterView />);
    await user.type(screen.getByLabelText("Full name"), "   ");
    await user.type(screen.getByLabelText("Work email"), WORK_EMAIL);
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("Full name required")).toBeInTheDocument();
    expect(mocks.getRecaptchaToken).not.toHaveBeenCalled();
    expect(mocks.register).not.toHaveBeenCalled();
    expect(failureEvents()).toEqual([
      [
        Events.signupSubmitFailed,
        { reason: "validation_error", field: "fullName" },
      ],
    ]);
    expectNoPersonalData();
  });

  it("classifies rate-limited refusals and never displays raw HTML gateway bodies", async () => {
    const user = userEvent.setup();
    mocks.register.mockRejectedValueOnce({
      statusCode: 403,
      code: "SIGNUP_IP_RATE_LIMITED",
      result: {
        error: "Too many accounts have been created from your network recently.",
        error_code: "SIGNUP_IP_RATE_LIMITED",
      },
    });

    await fillAndSubmit(user, WORK_EMAIL);

    expect(
      await screen.findByText(/Too many accounts have been created/i),
    ).toBeInTheDocument();
    expect(failureEvents()).toEqual([
      [Events.signupSubmitFailed, { reason: "rate_limited", status: 403 }],
    ]);

    mocks.register.mockRejectedValueOnce({
      statusCode: 502,
      result: "<html><body>502 Bad Gateway</body></html>",
    });
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(
      await screen.findByText(/Unable to create your account right now/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/<html>/i)).not.toBeInTheDocument();
    expectNoPersonalData();
  });
});
