/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import JwtRegisterView from "src/sections/auth/jwt/jwt-register-view";
import { paths } from "src/routes/paths";
import {
  FOREIGN_RETURN_ADDRESSES,
  SAME_SITE_RETURN_ADDRESSES,
} from "src/auth/__tests__/return-address-fixtures";

const mocks = vi.hoisted(() => ({
  register: vi.fn(),
  marketplaceRegister: vi.fn(),
  login: vi.fn(),
  navigate: vi.fn(),
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
  isOSS: false,
  search: "",
  reader: {
    get: () => null,
    clear: () => {},
    release: () => {},
  },
}));

// Plain sign-up: no marketplace onboarding token in the URL.
vi.mock("src/auth/auth-url-intake", async (importOriginal) => ({
  ...(await importOriginal()),
  clearOnboardingRecovery: vi.fn(),
  useAuthRedirectParams: () => mocks.reader,
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => mocks }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
  useLocation: () => ({ search: mocks.search }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: mocks.isOSS,
    isCloud: !mocks.isOSS,
    isSuccess: true,
  }),
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    auth: {
      awsSignUp: "/fake/aws-signup",
      gcpSignUp: "/fake/gcp-signup",
      service: (provider, token) => ({ provider, token }),
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/googleAds", () => ({ trackSignupConversion: vi.fn() }));
vi.mock("src/utils/redditAds", () => ({ trackRedditSignup: vi.fn() }));
vi.mock("src/utils/twitterAds", () => ({ trackTwitterSignup: vi.fn() }));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: async () => "fake-recaptcha",
}));
vi.mock("src/utils/workEmail", () => ({ isWorkEmail: () => true }));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/routes/components", async () => {
  const { Link: RoutedLink, useInRouterContext } = await import(
    "react-router-dom"
  );
  return {
    RouterLink: ({ children, to }) => {
      const inRouter = useInRouterContext();
      return inRouter ? (
        <RoutedLink to={to}>{children}</RoutedLink>
      ) : (
        <span>{children}</span>
      );
    },
  };
});
vi.mock("src/sections/auth/jwt/RightSectionAuth", () => ({
  default: () => null,
}));
vi.mock("src/sections/auth/jwt/password-sent-view", () => ({
  default: () => <p>Fake email confirmation</p>,
}));
vi.mock("src/components/hook-form", async () => {
  const { FormProvider, useFormContext } = await import("react-hook-form");
  return {
    default: ({ methods, onSubmit, children }) => (
      <FormProvider {...methods}>
        <form onSubmit={onSubmit}>{children}</form>
      </FormProvider>
    ),
    RHFTextField: ({ name, label }) => {
      const { register } = useFormContext();
      return (
        <label>
          {label}
          <input {...register(name)} />
        </label>
      );
    },
  };
});

function openSignUp(returnTo) {
  mocks.search = `?returnTo=${encodeURIComponent(returnTo)}`;
  render(<JwtRegisterView />);
}

async function submitSelfHostedSignUp() {
  fireEvent.change(screen.getByLabelText("Full Name"), {
    target: { value: "Fake Person" },
  });
  fireEvent.change(screen.getByLabelText("Email ID"), {
    target: { value: "fake@example.org" },
  });
  fireEvent.change(screen.getByLabelText("Set Password"), {
    target: { value: "fake-password-only" },
  });
  fireEvent.change(screen.getByLabelText("Confirm Password"), {
    target: { value: "fake-password-only" },
  });
  fireEvent.click(
    screen.getByRole("button", { name: "Continue", exact: true }),
  );
  await waitFor(() => expect(mocks.register).toHaveBeenCalled());
  await waitFor(() => expect(mocks.navigate).toHaveBeenCalled());
}

describe("sign-up keeps a return address only when it stays on this site", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.isOSS = false;
    mocks.search = "";
    mocks.register.mockReset();
    mocks.login.mockReset();
  });

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "hosted: does not store %s for after sign-in",
    (_label, value) => {
      openSignUp(value);

      fireEvent.click(
        screen.getByRole("button", { name: "Continue with SSO/SAML" }),
      );

      expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)(
    "hosted: stores %s for after sign-in",
    (value) => {
      openSignUp(value);

      fireEvent.click(
        screen.getByRole("button", { name: "Continue with SSO/SAML" }),
      );

      expect(localStorage.getItem("redirectUrl")).toBe(value);
    },
  );

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "self-hosted: lands on the default page instead of %s",
    async (_label, value) => {
      mocks.isOSS = true;
      mocks.register.mockResolvedValueOnce({
        result: { access: "synthetic-access-not-a-credential", new_org: false },
      });
      openSignUp(value);

      await submitSelfHostedSignUp();

      expect(mocks.navigate).toHaveBeenCalledTimes(1);
      expect(mocks.navigate).toHaveBeenCalledWith("/dashboard/develop");
      expect(localStorage.getItem("initial-render")).toBeNull();
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)(
    "self-hosted: goes on to %s",
    async (value) => {
      mocks.isOSS = true;
      mocks.register.mockResolvedValueOnce({
        result: { access: "synthetic-access-not-a-credential", new_org: false },
      });
      openSignUp(value);

      await submitSelfHostedSignUp();

      expect(mocks.navigate).toHaveBeenCalledWith(value);
      expect(localStorage.getItem("initial-render")).toBe("done");
    },
  );
});
