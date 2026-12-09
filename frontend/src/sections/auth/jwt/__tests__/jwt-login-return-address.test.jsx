/* eslint-disable react/prop-types */
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import JwtLoginView from "src/sections/auth/jwt/jwt-login-view";
import { paths } from "src/routes/paths";
import {
  FOREIGN_RETURN_ADDRESSES,
  SAME_SITE_RETURN_ADDRESSES,
} from "src/auth/__tests__/return-address-fixtures";

const DEFAULT_LANDING = "/dashboard/develop";
const PROVIDER_HASH = "#fake-provider-sign-in";

const mocks = vi.hoisted(() => ({
  login: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  enqueueSnackbar: vi.fn(),
  startAuthentication: vi.fn(),
  router: {
    push: vi.fn(),
    replace: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
    reload: vi.fn(),
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: mocks.login }),
}));
vi.mock("src/routes/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useRouter: () => mocks.router,
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isSuccess: true }),
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    auth: {
      login: "/fake/login",
      me: "/fake/me",
      service: (provider) => `/fake/service/${provider}`,
    },
    passkey: {
      authenticateOptions: "/fake/passkey/options",
      authenticateVerify: "/fake/passkey/verify",
    },
    invite: {
      accept_invitation: (uid, token) => `/fake/invite/${uid}/${token}`,
    },
  },
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => true,
  startAuthentication: mocks.startAuthentication,
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: async () => "fake-recaptcha",
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn(), warn: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/FormCheckboxField", () => ({
  FormCheckboxField: () => null,
}));
vi.mock("src/sections/auth/jwt/RightSectionAuth", () => ({
  default: () => null,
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

function openSignIn(entry) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <JwtLoginView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const withReturnTo = (value) =>
  `${paths.auth.jwt.login}?returnTo=${encodeURIComponent(value)}`;

async function signInWithEmail() {
  fireEvent.change(screen.getByLabelText("Email address"), {
    target: { value: "fake@example.org" },
  });
  fireEvent.change(screen.getByLabelText("Password"), {
    target: { value: "fake-password-only" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  await waitFor(() => expect(mocks.login).toHaveBeenCalled());
  await waitFor(() => expect(mocks.router.push).toHaveBeenCalled());
}

async function signInWithPasskey() {
  fireEvent.click(screen.getByRole("button", { name: "Sign in with Passkey" }));
  await waitFor(() => expect(mocks.login).toHaveBeenCalled());
  await waitFor(() => expect(mocks.router.push).toHaveBeenCalled());
}

async function continueWithGoogle() {
  fireEvent.click(screen.getByRole("button", { name: "Continue with Google" }));
  await waitFor(() => expect(window.location.hash).toBe(PROVIDER_HASH));
}

function continueWithSso() {
  fireEvent.click(
    screen.getByRole("button", { name: "Continue with SSO/SAML" }),
  );
  expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
}

describe("sign-in follows a return address only when it stays on this site", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState({}, "", paths.auth.jwt.login);
    mocks.login.mockResolvedValue(undefined);
    mocks.startAuthentication.mockResolvedValue({ id: "fake-assertion" });
    mocks.get.mockResolvedValue({ data: { result: { url: PROVIDER_HASH } } });
    mocks.post.mockImplementation(async (url) =>
      url === "/fake/passkey/options"
        ? { data: { session_id: "fake-session" } }
        : {
            status: 200,
            data: { access: "synthetic-access-not-a-credential" },
          },
    );
  });

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "email sign-in lands on the default page instead of %s",
    async (_label, value) => {
      openSignIn(withReturnTo(value));

      await signInWithEmail();

      expect(mocks.router.push).toHaveBeenCalledTimes(1);
      expect(mocks.router.push).toHaveBeenCalledWith(DEFAULT_LANDING);
      expect(localStorage.getItem("initial-render")).toBeNull();
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)(
    "email sign-in goes on to %s",
    async (value) => {
      openSignIn(withReturnTo(value));

      await signInWithEmail();

      expect(mocks.router.push).toHaveBeenCalledWith(value);
      expect(localStorage.getItem("initial-render")).toBe("done");
    },
  );

  it("an unreadable return address still shows sign-in and lands on the default page", async () => {
    // %25 reads as a lone percent sign, so the address cannot be decoded.
    openSignIn(`${paths.auth.jwt.login}?returnTo=%25E0%25A4%25A`);

    expect(screen.getByLabelText("Email address")).toBeInTheDocument();

    await signInWithEmail();

    expect(mocks.router.push).toHaveBeenCalledTimes(1);
    expect(mocks.router.push).toHaveBeenCalledWith(DEFAULT_LANDING);
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("email sign-in lands on the default page when the address decodes to a backslash path", async () => {
    // Written as it arrives in the address bar: %5C is a backslash once read.
    openSignIn(`${paths.auth.jwt.login}?returnTo=/%5Cevil.example`);

    await signInWithEmail();

    expect(mocks.router.push).toHaveBeenCalledTimes(1);
    expect(mocks.router.push).toHaveBeenCalledWith(DEFAULT_LANDING);
    expect(localStorage.getItem("initial-render")).toBeNull();
  });

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "passkey sign-in lands on the default page instead of %s",
    async (_label, value) => {
      openSignIn(withReturnTo(value));

      await signInWithPasskey();

      expect(mocks.router.push).toHaveBeenCalledTimes(1);
      expect(mocks.router.push).toHaveBeenCalledWith(DEFAULT_LANDING);
      expect(localStorage.getItem("initial-render")).toBeNull();
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)(
    "passkey sign-in goes on to %s",
    async (value) => {
      openSignIn(withReturnTo(value));

      await signInWithPasskey();

      expect(mocks.router.push).toHaveBeenCalledWith(value);
      expect(localStorage.getItem("initial-render")).toBe("done");
    },
  );

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "Google sign-in does not store %s for after sign-in",
    async (_label, value) => {
      openSignIn(withReturnTo(value));

      await continueWithGoogle();

      expect(mocks.get).toHaveBeenCalledWith("/fake/service/google", {
        withCredentials: true,
      });
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)(
    "Google sign-in stores %s for after sign-in",
    async (value) => {
      openSignIn(withReturnTo(value));

      await continueWithGoogle();

      expect(localStorage.getItem("redirectUrl")).toBe(value);
    },
  );

  it("Google sign-in does not store an address that decodes to a backslash path", async () => {
    openSignIn(`${paths.auth.jwt.login}?returnTo=/%5Cevil.example`);

    await continueWithGoogle();

    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "SSO sign-in does not store %s for after sign-in",
    (_label, value) => {
      openSignIn(withReturnTo(value));

      continueWithSso();

      expect(localStorage.getItem("redirectUrl")).toBeNull();
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)(
    "SSO sign-in stores %s for after sign-in",
    (value) => {
      openSignIn(withReturnTo(value));

      continueWithSso();

      expect(localStorage.getItem("redirectUrl")).toBe(value);
    },
  );
});
