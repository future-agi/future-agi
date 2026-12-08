import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import JwtLoginView from "../jwt-login-view";
import JwtRegisterView from "../jwt-register-view";
import { CONTACT_US_URL, WORK_ACCOUNT_SOCIAL_NOTICE } from "../social-signup";

const CLOUD = { isOSS: false, isCloud: true, isSuccess: true };

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  capture: vi.fn(),
  getRecaptchaToken: vi.fn(),
  mode: {},
}));

vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  trackPostHogEvent: mocks.capture,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    auth: {
      service: (provider) => `/saml2_auth/login/?provider=${provider}`,
      login: "/accounts/login/",
      gcpSignUp: "/accounts/gcp-signup/",
      awsSignUp: "/accounts/aws-signup/",
    },
    invite: { accept_invitation: () => "/accounts/invite/" },
    passkey: {
      authenticateOptions: "/accounts/passkey/options/",
      authenticateVerify: "/accounts/passkey/verify/",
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
    register: vi.fn(),
    marketplaceRegister: vi.fn(),
  }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  setRefreshToken: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mocks.mode,
  usePostLoginPath: () => "/dashboard",
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: mocks.getRecaptchaToken,
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => false,
  startAuthentication: vi.fn(),
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/FormCheckboxField", () => ({
  FormCheckboxField: () => null,
}));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));

const reason = (text) => encodeURIComponent(btoa(text));

const renderAt = (url, View) => {
  window.history.replaceState({}, "", url);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <View />
    </QueryClientProvider>,
  );
};

describe("social sign-in refusals on the login page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    Object.assign(mocks.mode, CLOUD);
    // The redirect never completes in these tests.
    mocks.get.mockReturnValue(new Promise(() => {}));
  });

  it("shows fixed work-email wording with next steps, never the URL text", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Synthetic planted text")}&reason_code=work_email_required`,
      JwtLoginView,
    );

    expect(
      screen.getByText(/Sign-up needs a work email address/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Synthetic planted text/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Sign up with your work email" }),
    ).toHaveAttribute("href", paths.auth.jwt.register);
    expect(screen.getByRole("link", { name: "contact us" })).toHaveAttribute(
      "href",
      CONTACT_US_URL,
    );
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
  });

  it("keeps the callback-failure text and retries the last provider", async () => {
    const user = userEvent.setup();
    sessionStorage.setItem("oauthProvider", "github");
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Unable to process OAuth callback")}&reason_code=oauth_callback_failed`,
      JwtLoginView,
    );

    // The whole element text, not only its own text nodes: the next-step
    // line must not share an element with the refusal text.
    expect(
      screen.getByText("Unable to process OAuth callback").textContent,
    ).toBe("Unable to process OAuth callback");
    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledWith(
      "/saml2_auth/login/?provider=github",
      { withCredentials: true },
    );
    expect(
      screen.queryByText("Unable to process OAuth callback"),
    ).not.toBeInTheDocument();
  });

  it("offers no retry without a known provider", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Unable to process OAuth callback")}&reason_code=oauth_callback_failed`,
      JwtLoginView,
    );

    expect(
      screen.getByText("Unable to process OAuth callback"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Try again, or sign in with your email and password."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
  });

  it("offers no retry after a Google Marketplace sign-up", async () => {
    const user = userEvent.setup();
    // An earlier sign-in in this tab must not be retried without the token.
    sessionStorage.setItem("oauthProvider", "github");
    mocks.get.mockResolvedValueOnce({
      data: { result: { url: "#synthetic-provider" } },
    });
    const { unmount } = renderAt(
      "/auth/jwt/register?onboarding_gcp_token=synthetic",
      JwtRegisterView,
    );

    await user.click(
      screen.getByRole("button", { name: /Continue with Google/ }),
    );
    await waitFor(() =>
      expect(sessionStorage.getItem("oauthProvider")).toBeNull(),
    );
    unmount();
    renderAt(
      "/auth/jwt/login?denied=true&reason_code=authorization_cancelled",
      JwtLoginView,
    );

    expect(
      screen.getByText("Sign-in was cancelled. Please try again."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "Sign-in was cancelled. Please try again.",
      "Sign-in was cancelled. Please try again.",
    ],
    [
      "This sign-in has expired or was already used. Please sign in again.",
      "This sign-in has expired or was already used. Please sign in again.",
    ],
  ])(
    "offers a retry for the callback's text %s without a reason code",
    (text, shown) => {
      sessionStorage.setItem("oauthProvider", "google");
      renderAt(`/auth/jwt/login?denied=true&reason=${reason(text)}`, JwtLoginView);

      expect(screen.getByText(shown)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    },
  );

  it("maps a reason code even when the text says something else", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Synthetic planted text")}&reason_code=authorization_cancelled`,
      JwtLoginView,
    );

    expect(
      screen.getByText("Sign-in was cancelled. Please try again."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Synthetic planted text/)).not.toBeInTheDocument();
  });

  it("points an existing account to sign-in and password reset", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason_code=account_exists`,
      JwtLoginView,
    );

    expect(
      screen.getByText("An account with this email already exists"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "reset the password" }),
    ).toHaveAttribute("href", paths.auth.jwt["forget-password"]);
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
  });

  it("offers contact for an inactive account", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Your account is inactive. Please contact your administrator.")}`,
      JwtLoginView,
    );

    expect(screen.getByRole("link", { name: "contact us" })).toHaveAttribute(
      "href",
      CONTACT_US_URL,
    );
  });

  it("decodes the callback's URL-safe base64 without padding", () => {
    // Django's urlsafe_base64_encode output for the work-email text.
    const encoded = btoa("Please sign up with your work email address.")
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
    renderAt(`/auth/jwt/login?denied=true&reason=${encoded}`, JwtLoginView);

    expect(
      screen.getByText(/Sign-up needs a work email address/),
    ).toBeInTheDocument();
  });

  it("an unknown code keeps the earlier reason text and offers no action", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("SAML is not enabled for your organization.")}&reason_code=__proto__`,
      JwtLoginView,
    );

    expect(
      screen.getByText("SAML is not enabled for your organization."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Sign up with your work email" }),
    ).not.toBeInTheDocument();
  });
});

describe("social buttons while the redirect starts", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    Object.assign(mocks.mode, CLOUD);
    mocks.get.mockReturnValue(new Promise(() => {}));
  });

  it.each([
    ["login", "/auth/jwt/login", JwtLoginView],
    ["register", "/auth/jwt/register", JwtRegisterView],
  ])(
    "%s page disables every social button after one click",
    async (_page, url, View) => {
      const user = userEvent.setup();
      renderAt(url, View);
      const google = screen.getByRole("button", { name: /Continue with Google/ });
      const github = screen.getByRole("button", { name: /Continue with Github/ });

      await user.click(google);

      await waitFor(() => expect(github).toBeDisabled());
      expect(google).toBeDisabled();
      expect(mocks.get).toHaveBeenCalledTimes(1);
      expect(mocks.get).toHaveBeenCalledWith(
        "/saml2_auth/login/?provider=google",
        { withCredentials: true },
      );

      // Back from the provider restores the page from the bfcache.
      const pageshow = new Event("pageshow");
      Object.defineProperty(pageshow, "persisted", { value: true });
      act(() => {
        window.dispatchEvent(pageshow);
      });
      await waitFor(() => expect(google).toBeEnabled());
      expect(github).toBeEnabled();
    },
  );

  it("re-enables the buttons when the redirect cannot start", async () => {
    const user = userEvent.setup();
    mocks.get.mockRejectedValue({ statusCode: 503 });
    renderAt("/auth/jwt/login", JwtLoginView);
    const google = screen.getByRole("button", { name: /Continue with Google/ });

    await user.click(google);

    await waitFor(() => expect(mocks.enqueueSnackbar).toHaveBeenCalled());
    expect(google).toBeEnabled();
  });
});

describe("reCAPTCHA on the login form", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    Object.assign(mocks.mode, CLOUD);
  });

  it("keeps Continue busy while the token loads, then offers an inline retry", async () => {
    const user = userEvent.setup();
    let failToken;
    mocks.getRecaptchaToken.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        failToken = reject;
      }),
    );
    mocks.post.mockReturnValue(new Promise(() => {}));
    renderAt("/auth/jwt/login", JwtLoginView);
    await user.type(
      screen.getByPlaceholderText("Enter email ID"),
      "synthetic_login_2e9a@acme-synthetic.test",
    );
    await user.type(
      screen.getByPlaceholderText("Enter password"),
      "synthetic-password",
    );
    const continueButton = screen.getByRole("button", { name: "Continue" });

    await user.click(continueButton);

    await waitFor(() => expect(continueButton).toBeDisabled());
    expect(mocks.post).not.toHaveBeenCalled();

    act(() => failToken(new Error("recaptcha-not-ready")));

    expect(
      await screen.findByText(/Verification could not load/),
    ).toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();

    mocks.getRecaptchaToken.mockResolvedValueOnce("synthetic-recaptcha");
    await user.click(screen.getByRole("button", { name: "Try again" }));

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post.mock.calls[0][1]).toMatchObject({
      recaptcha_response: "synthetic-recaptcha",
    });
    expect(
      screen.queryByText(/Verification could not load/),
    ).not.toBeInTheDocument();
  });
});

describe("work-account notice on the register page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.assign(mocks.mode, CLOUD);
  });

  it("states the rule beside the social buttons in cloud mode", () => {
    renderAt("/auth/jwt/register", JwtRegisterView);

    expect(screen.getByText(WORK_ACCOUNT_SOCIAL_NOTICE)).toBeInTheDocument();
  });

  it("is not shown for a Google Marketplace sign-up", () => {
    renderAt(
      "/auth/jwt/register?onboarding_gcp_token=synthetic-onboarding",
      JwtRegisterView,
    );

    expect(
      screen.queryByText(WORK_ACCOUNT_SOCIAL_NOTICE),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Continue with Google/ }),
    ).toBeInTheDocument();
  });

  it("is not shown until cloud mode is confirmed", () => {
    Object.assign(mocks.mode, { isCloud: false, isSuccess: false });
    renderAt("/auth/jwt/register", JwtRegisterView);

    expect(
      screen.queryByText(WORK_ACCOUNT_SOCIAL_NOTICE),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Continue with Google/ }),
    ).toBeInTheDocument();
  });
});
