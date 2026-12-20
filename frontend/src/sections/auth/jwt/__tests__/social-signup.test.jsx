import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import JwtLoginView from "../jwt-login-view";
import JwtRegisterView from "../jwt-register-view";
import {
  CONTACT_US_URL,
  GITHUB_WORK_EMAIL_HINT,
  MARKETPLACE_LINK_NOTICE,
  MARKETPLACE_OTHER_ACCOUNT_NOTICE,
  MARKETPLACE_RESUME_NOTICE,
  MARKETPLACE_SIGN_IN_NOTICE,
  MARKETPLACE_UNVERIFIED_NOTICE,
  WORK_ACCOUNT_SOCIAL_NOTICE,
} from "../social-signup";

const CLOUD = { isOSS: false, isCloud: true, isSuccess: true };

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  capture: vi.fn(),
  getRecaptchaToken: vi.fn(),
  marketplaceRegister: vi.fn(),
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
      service: (provider, onboardingToken, { selectAccount = false } = {}) =>
        `/saml2_auth/login/?provider=${provider}` +
        (onboardingToken ? `&onboarding_token=${onboardingToken}` : "") +
        (selectAccount ? "&select_account=true" : ""),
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
    marketplaceRegister: mocks.marketplaceRegister,
  }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  adoptRefreshCookie: vi.fn(),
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

const ONBOARDING_TOKEN = "synthetic-onboarding-marker";

// Every key and value a storage area holds, as one string.
const storedText = (storage) =>
  Array.from({ length: storage.length }, (_, index) => {
    const key = storage.key(index);
    return `${key}=${storage.getItem(key)}`;
  }).join("\n");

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
    expect(
      screen.queryByText(/Synthetic planted text/),
    ).not.toBeInTheDocument();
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
      `/auth/jwt/register?onboarding_gcp_token=${ONBOARDING_TOKEN}`,
      JwtRegisterView,
    );

    await user.click(
      screen.getByRole("button", { name: /Continue with Google/ }),
    );
    await waitFor(() =>
      expect(sessionStorage.getItem("oauthProvider")).toBeNull(),
    );
    expect(mocks.get).toHaveBeenCalledWith(
      `/saml2_auth/login/?provider=google&onboarding_token=${ONBOARDING_TOKEN}`,
      { withCredentials: true },
    );
    // That a Marketplace sign-up started is kept; its token is not stored.
    expect(storedText(sessionStorage)).toContain("gcp");
    expect(storedText(sessionStorage)).not.toContain(ONBOARDING_TOKEN);
    expect(storedText(localStorage)).not.toContain(ONBOARDING_TOKEN);
    unmount();
    // A refusal the callback could not tie to the onboarding lands here.
    renderAt(
      "/auth/jwt/login?denied=true&reason_code=authorization_cancelled",
      JwtLoginView,
    );

    expect(
      screen.getByText("Sign-in was cancelled. Please try again.").textContent,
    ).toBe("Sign-in was cancelled. Please try again.");
    expect(screen.getByText(MARKETPLACE_LINK_NOTICE)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    // Google and GitHub would start a sign-up outside the subscription.
    expect(
      screen.queryByRole("button", { name: /Continue with Google/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with GitHub/ }),
    ).not.toBeInTheDocument();
    // Email sign-in reaches only an account that exists, so it stays.
    expect(screen.getByRole("button", { name: "Log in" })).toBeEnabled();
    expect(mocks.get).toHaveBeenCalledTimes(1);
  });

  it("sends the buyer back to the Marketplace link once the onboarding has expired", () => {
    // Even with a provider to retry, a retry would drop the onboarding.
    sessionStorage.setItem("oauthProvider", "google");
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Synthetic planted text")}&reason_code=marketplace_signup_expired`,
      JwtLoginView,
    );

    expect(
      screen.getByText(
        "This Google Cloud Marketplace sign-up link has expired or was already used.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(MARKETPLACE_LINK_NOTICE)).toBeInTheDocument();
    expect(
      screen.queryByText(/Synthetic planted text/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with Google/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with GitHub/ }),
    ).not.toBeInTheDocument();
    // Sign-up from here would start outside the subscription too.
    expect(
      screen.queryByRole("link", { name: /Create an account/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Log in" })).toBeEnabled();
  });

  it("keeps the Marketplace next step after a failed email sign-in", async () => {
    const user = userEvent.setup();
    mocks.getRecaptchaToken.mockResolvedValueOnce("synthetic-recaptcha");
    mocks.post.mockRejectedValueOnce({
      statusCode: 400,
      result: { error: "Invalid credentials" },
    });
    renderAt(
      "/auth/jwt/login?denied=true&reason_code=marketplace_signup_expired",
      JwtLoginView,
    );
    await user.type(
      screen.getByLabelText("Email address"),
      "synthetic_login_4b8e@acme-synthetic.test",
    );
    await user.type(screen.getByLabelText("Password"), "synthetic-password");

    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(
      await screen.findByText("Enter a valid Email and password combination"),
    ).toBeInTheDocument();
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(screen.getByText(MARKETPLACE_LINK_NOTICE)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with Google/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with GitHub/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /Create an account/ }),
    ).not.toBeInTheDocument();
  });

  it("offers Google and GitHub whenever no Marketplace refusal is shown", () => {
    // A Marketplace sign-up started earlier in this tab hides nothing by
    // itself.
    sessionStorage.setItem("oauthMarketplaceSignup", "gcp");
    renderAt("/auth/jwt/login", JwtLoginView);

    expect(
      screen.getByRole("button", { name: /Continue with Google/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Continue with GitHub/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Create an account/ }),
    ).toBeInTheDocument();
    expect(screen.queryByText(MARKETPLACE_LINK_NOTICE)).not.toBeInTheDocument();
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
      renderAt(
        `/auth/jwt/login?denied=true&reason=${reason(text)}`,
        JwtLoginView,
      );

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
    expect(
      screen.queryByText(/Synthetic planted text/),
    ).not.toBeInTheDocument();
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

  it("maps account_ambiguous to its fixed message and offers contact", () => {
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Synthetic planted text")}&reason_code=account_ambiguous`,
      JwtLoginView,
    );

    expect(
      screen.getByText(
        "We could not sign you in with this email. Please contact support.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Synthetic planted text/),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "contact us" })).toHaveAttribute(
      "href",
      CONTACT_US_URL,
    );
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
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
      const google = screen.getByRole("button", {
        name: /Continue with Google/,
      });
      const github = screen.getByRole("button", {
        name: /Continue with GitHub/,
      });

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

  it("keeps Log in busy while the token loads, then offers an inline retry", async () => {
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
      screen.getByLabelText("Email address"),
      "synthetic_login_2e9a@acme-synthetic.test",
    );
    await user.type(screen.getByLabelText("Password"), "synthetic-password");
    const continueButton = screen.getByRole("button", { name: "Log in" });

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

describe("social sign-up from the register page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    Object.assign(mocks.mode, CLOUD);
    // Unless a test resolves it, the redirect never completes.
    mocks.get.mockReturnValue(new Promise(() => {}));
  });

  it("remembers the provider when there is no onboarding link", async () => {
    const user = userEvent.setup();
    // A Marketplace sign-up started earlier in this tab ends with this one.
    sessionStorage.setItem("oauthMarketplaceSignup", "gcp");
    mocks.get.mockResolvedValueOnce({
      data: { result: { url: "#synthetic-provider" } },
    });
    const { unmount } = renderAt("/auth/jwt/register", JwtRegisterView);

    await user.click(
      screen.getByRole("button", { name: /Continue with GitHub/ }),
    );

    await waitFor(() =>
      expect(sessionStorage.getItem("oauthProvider")).toBe("github"),
    );
    expect(sessionStorage.getItem("oauthMarketplaceSignup")).toBeNull();
    expect(mocks.get).toHaveBeenCalledWith(
      "/saml2_auth/login/?provider=github",
      { withCredentials: true },
    );
    unmount();
    // A refused callback then offers the same provider again, with no
    // Marketplace next step.
    renderAt(
      "/auth/jwt/login?denied=true&reason_code=authorization_cancelled",
      JwtLoginView,
    );
    expect(screen.queryByText(MARKETPLACE_LINK_NOTICE)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Continue with Google/ }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.get).toHaveBeenLastCalledWith(
      "/saml2_auth/login/?provider=github",
      { withCredentials: true },
    );
  });

  it.each([
    [
      "authorization_cancelled",
      "Sign-in was cancelled. Please try again.",
      MARKETPLACE_RESUME_NOTICE,
    ],
    [
      "oauth_callback_failed",
      "Unable to process OAuth callback",
      MARKETPLACE_RESUME_NOTICE,
    ],
    [
      "account_exists",
      "An account with this email already exists",
      MARKETPLACE_OTHER_ACCOUNT_NOTICE,
    ],
    [
      "account_inactive",
      "Your account is inactive. Please contact your administrator.",
      MARKETPLACE_OTHER_ACCOUNT_NOTICE,
    ],
    [
      "email_unverified",
      "Your provider has not verified this account's email address, so we cannot sign you in with it.",
      MARKETPLACE_UNVERIFIED_NOTICE,
    ],
  ])(
    "shows a refused Marketplace sign-up (%s) where it can still finish",
    async (code, message, notice) => {
      const user = userEvent.setup();
      mocks.get.mockResolvedValueOnce({
        data: { result: { url: "#synthetic-provider" } },
      });
      renderAt(
        `/auth/jwt/register?onboarding_gcp_token=${ONBOARDING_TOKEN}&denied=true&reason=${reason("Synthetic planted text")}&reason_code=${code}`,
        JwtRegisterView,
      );

      expect(screen.getByText(message).textContent).toBe(message);
      expect(screen.getByText(notice)).toBeInTheDocument();
      expect(
        screen.queryByText(/Synthetic planted text/),
      ).not.toBeInTheDocument();
      // The sign-in link leaves the refusal and the onboarding token behind,
      // carries only the Marketplace marker, and says so beside it.
      const signIn = screen.getByRole("link", { name: "Log in" });
      expect(signIn).toHaveAttribute(
        "href",
        `${paths.auth.jwt.login}?marketplace=gcp`,
      );
      expect(signIn.getAttribute("href")).not.toContain(ONBOARDING_TOKEN);
      expect(screen.getByText(MARKETPLACE_SIGN_IN_NOTICE)).toBeInTheDocument();

      await user.click(
        screen.getByRole("button", { name: /Continue with Google/ }),
      );

      // Google sign-in from here carries the onboarding token again.
      await waitFor(() =>
        expect(mocks.get).toHaveBeenCalledWith(
          `/saml2_auth/login/?provider=google&onboarding_token=${ONBOARDING_TOKEN}`,
          { withCredentials: true },
        ),
      );
      expect(storedText(sessionStorage)).not.toContain(ONBOARDING_TOKEN);
      expect(storedText(localStorage)).not.toContain(ONBOARDING_TOKEN);
    },
  );

  it("sends the sign-in link to a login page that keeps the buyer on the Marketplace path", () => {
    const { unmount } = renderAt(
      `/auth/jwt/register?onboarding_gcp_token=${ONBOARDING_TOKEN}&denied=true&reason_code=account_exists`,
      JwtRegisterView,
    );
    const href = screen
      .getByRole("link", { name: "Log in" })
      .getAttribute("href");
    expect(href).not.toContain(ONBOARDING_TOKEN);
    unmount();
    // The login page that link opens.
    renderAt(href, JwtLoginView);

    expect(screen.getByText(MARKETPLACE_LINK_NOTICE)).toBeInTheDocument();
    // Google, GitHub and sign-up would start an account outside the
    // subscription.
    expect(
      screen.queryByRole("button", { name: /Continue with Google/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Continue with GitHub/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /Create an account/ }),
    ).not.toBeInTheDocument();
    // Email sign-in reaches only an account that exists, so it stays.
    expect(screen.getByRole("button", { name: "Log in" })).toBeEnabled();
    expect(window.location.href).not.toContain(ONBOARDING_TOKEN);
  });

  it("keeps an AWS Marketplace onboarding token on the sign-in link", () => {
    renderAt(
      `/auth/jwt/register?onboarding_token=${ONBOARDING_TOKEN}`,
      JwtRegisterView,
    );
    // The login page's sign-up link carries the AWS onboarding token back to
    // the sign-up page, so the sign-in link keeps it and adds no marker.
    expect(screen.getByRole("link", { name: "Log in" })).toHaveAttribute(
      "href",
      `${paths.auth.jwt.login}?onboarding_token=${ONBOARDING_TOKEN}`,
    );
    expect(
      screen.queryByText(MARKETPLACE_SIGN_IN_NOTICE),
    ).not.toBeInTheDocument();
  });

  it("finishes the Marketplace sign-up with the email form after a refusal", async () => {
    const user = userEvent.setup();
    mocks.getRecaptchaToken.mockResolvedValue("synthetic-recaptcha");
    mocks.marketplaceRegister.mockReturnValue(new Promise(() => {}));
    renderAt(
      `/auth/jwt/register?onboarding_gcp_token=${ONBOARDING_TOKEN}&denied=true&reason_code=account_exists`,
      JwtRegisterView,
    );
    // The refusal shows until a new attempt replaces it.
    expect(
      screen.getByText("An account with this email already exists"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(MARKETPLACE_OTHER_ACCOUNT_NOTICE),
    ).toBeInTheDocument();
    await user.type(screen.getByLabelText("Full name"), "Synthetic Buyer");
    await user.type(
      screen.getByLabelText(/email/i),
      "synthetic_buyer_7c1d@acme-synthetic.test",
    );

    await user.click(screen.getByRole("button", { name: "Create account" }));

    await waitFor(() =>
      expect(mocks.marketplaceRegister).toHaveBeenCalledWith(
        "/accounts/gcp-signup/",
        {
          onboarding_token: ONBOARDING_TOKEN,
          email: "synthetic_buyer_7c1d@acme-synthetic.test",
          full_name: "Synthetic Buyer",
        },
      ),
    );
    // The new attempt replaces the refusal.
    expect(
      screen.queryByText(MARKETPLACE_OTHER_ACCOUNT_NOTICE),
    ).not.toBeInTheDocument();
  });

  it("shows no refusal without an onboarding link", () => {
    renderAt(
      "/auth/jwt/register?denied=true&reason_code=account_exists",
      JwtRegisterView,
    );

    expect(
      screen.queryByText("An account with this email already exists"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(MARKETPLACE_OTHER_ACCOUNT_NOTICE),
    ).not.toBeInTheDocument();
  });
});

describe("work-account notice on the register page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.assign(mocks.mode, CLOUD);
  });

  it("is not shown beside the social buttons in cloud mode", () => {
    renderAt("/auth/jwt/register", JwtRegisterView);

    expect(
      screen.queryByText(WORK_ACCOUNT_SOCIAL_NOTICE),
    ).not.toBeInTheDocument();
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

  it("records SSO_signup_clicked with the provider mode on social click", async () => {
    const user = userEvent.setup();
    mocks.get.mockReturnValue(new Promise(() => {}));
    renderAt("/auth/jwt/register", JwtRegisterView);

    await user.click(
      screen.getByRole("button", { name: /Continue with Google/ }),
    );

    expect(mocks.capture).toHaveBeenCalledWith("SSO_signup_clicked", {
      mode: "google",
    });
  });
});

describe("work-email refusal recovery and up-front notice on the login page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    Object.assign(mocks.mode, CLOUD);
    mocks.get.mockReturnValue(new Promise(() => {}));
  });

  it("opens Google account chooser from the work-email refusal action", async () => {
    const user = userEvent.setup();
    sessionStorage.setItem("oauthProvider", "google");
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Please sign up with your work email address.")}&reason_code=work_email_required&returnTo=%2Fdashboard%2Ftraces`,
      JwtLoginView,
    );

    expect(window.location.search).toBe("?returnTo=%2Fdashboard%2Ftraces");
    expect(
      screen.getByRole("link", { name: /Create an account/ }),
    ).toHaveAttribute(
      "href",
      `${paths.auth.jwt.register}?returnTo=%2Fdashboard%2Ftraces`,
    );
    expect(mocks.capture).toHaveBeenCalledWith("auth_denied_shown", {
      reason_code: "work_email_required",
      provider: "google",
    });
    expect(
      screen.queryByText(GITHUB_WORK_EMAIL_HINT),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Use a different Google account" }),
    );

    expect(mocks.get).toHaveBeenCalledWith(
      "/saml2_auth/login/?provider=google&select_account=true",
      { withCredentials: true },
    );
  });

  it("shows the GitHub primary-email hint when a GitHub work-email refusal lands", () => {
    sessionStorage.setItem("oauthProvider", "github");
    renderAt(
      `/auth/jwt/login?denied=true&reason=${reason("Please sign up with your work email address.")}&reason_code=work_email_required`,
      JwtLoginView,
    );

    expect(screen.getByText(GITHUB_WORK_EMAIL_HINT)).toBeInTheDocument();
    expect(window.location.search).toBe("");
    expect(mocks.capture).toHaveBeenCalledWith("auth_denied_shown", {
      reason_code: "work_email_required",
      provider: "github",
    });
  });

  it("does not show the work-account notice beside social buttons in any mode", () => {
    const { unmount } = renderAt("/auth/jwt/login", JwtLoginView);
    expect(
      screen.queryByText(WORK_ACCOUNT_SOCIAL_NOTICE),
    ).not.toBeInTheDocument();
    unmount();

    Object.assign(mocks.mode, { isOSS: false, isCloud: false, isSuccess: false });
    const second = renderAt("/auth/jwt/login", JwtLoginView);
    expect(
      screen.queryByText(WORK_ACCOUNT_SOCIAL_NOTICE),
    ).not.toBeInTheDocument();
    second.unmount();

    Object.assign(mocks.mode, { isOSS: true, isCloud: false, isSuccess: true });
    renderAt("/auth/jwt/login", JwtLoginView);
    expect(
      screen.queryByText(WORK_ACCOUNT_SOCIAL_NOTICE),
    ).not.toBeInTheDocument();
  });
});
