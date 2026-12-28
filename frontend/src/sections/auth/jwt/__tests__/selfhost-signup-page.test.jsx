/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useRoutes } from "react-router-dom";

// The app's own route of the sign-up page, with the guards in front of it, and
// what the server says in deployment-info.
const server = vi.hoisted(() => ({ info: {}, register: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async () => ({ data: { result: server.info } })),
    post: vi.fn(),
  },
  endpoints: {
    settings: { v2: { deploymentInfo: "/api/deployment-info/" } },
    auth: {
      login: "/accounts/login/",
      register: "/accounts/signup/",
      resendEmail: "/accounts/resend-email/",
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    authenticated: false,
    loading: false,
    login: vi.fn(),
    register: server.register,
    marketplaceRegister: vi.fn(),
  }),
}));
vi.mock("src/layouts/auth/classic", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("react-google-recaptcha-v3", () => ({
  useGoogleReCaptcha: () => ({ executeRecaptcha: vi.fn() }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));

import { authRoutes } from "src/routes/sections/auth";
import OssSetupView from "src/sections/oss-first-run/OssSetupView";
import { markValidationDone } from "src/sections/oss-first-run/ossFlowState";
// The route loads its pages when they are opened. Loaded here, a slow machine
// does not have to do it while a test waits.
import "src/pages/auth/jwt/login";
import "src/pages/auth/jwt/register";

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

function App() {
  const { pathname } = useLocation();
  const page = useRoutes([
    ...authRoutes,
    { path: "/setup", element: <OssSetupView /> },
  ]);
  return (
    <>
      <output aria-label="address">{pathname}</output>
      {page}
    </>
  );
}

const open = (path) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const address = () => screen.getByLabelText("address").textContent;
const form = () => screen.findByRole("button", { name: /^Create account$/i });

describe("the sign-up page behind its guard", () => {
  beforeEach(() => {
    cleanup();
    localStorage.clear();
  });

  it("closed, an account exists: leads to sign-in, which names the invite", async () => {
    server.info = {
      mode: "oss",
      account_exists: true,
      public_signup_open: false,
    };
    open("/auth/jwt/register");
    await waitFor(() => expect(address()).toBe("/auth/jwt/login"));
    expect(
      await screen.findByText(/Ask your workspace admin for an invite/i),
    ).toBeInTheDocument();
  });

  it("open, an account exists: shows the form, without the first-run checks", async () => {
    server.info = {
      mode: "oss",
      account_exists: true,
      public_signup_open: true,
    };
    open("/auth/jwt/register");
    expect(await form()).toBeInTheDocument();
    expect(address()).toBe("/auth/jwt/register");
  });

  it("open, an account exists: /setup leads to sign-in, whose link opens the form", async () => {
    server.info = {
      mode: "oss",
      account_exists: true,
      public_signup_open: true,
    };
    open("/setup");
    const link = await screen.findByText(/Create an account/i);
    expect(address()).toBe("/auth/jwt/login");
    fireEvent.click(link);
    expect(await form()).toBeInTheDocument();
    expect(address()).toBe("/auth/jwt/register");
  });

  it("open, an account exists: after the form, sign-in says only what is true for a known address too", async () => {
    server.info = {
      mode: "oss",
      account_exists: true,
      public_signup_open: true,
    };
    server.register.mockResolvedValue({
      result: { message: "The same words for a new and a known address" },
    });
    open("/auth/jwt/register");
    const submit = await form();
    for (const [label, value] of [
      ["Full name", "Sam Example"],
      ["Email address", "sam@example.test"],
      ["Set password", "Example123"],
      ["Confirm password", "Example123"],
    ]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    fireEvent.click(submit);
    expect(
      await screen.findByText(
        "If this address is new, your account is ready. Sign in with the password you chose. If you already had an account or an invitation, use that.",
      ),
    ).toBeInTheDocument();
    expect(address()).toBe("/auth/jwt/login");
    expect(screen.queryByText(/Account created/i)).toBeNull();
  });

  it.each([true, false])(
    "no account yet, open %s: the first-run checks come first, then the form",
    async (isOpen) => {
      server.info = {
        mode: "oss",
        account_exists: false,
        public_signup_open: isOpen,
      };
      open("/auth/jwt/register");
      await waitFor(() => expect(address()).toBe("/setup"));
      cleanup();
      markValidationDone();
      open("/auth/jwt/register");
      expect(await form()).toBeInTheDocument();
      expect(address()).toBe("/auth/jwt/register");
    },
  );

  it("hosted: shows its own form", async () => {
    server.info = {
      mode: "cloud",
      account_exists: null,
      public_signup_open: null,
    };
    open("/auth/jwt/register");
    expect(
      await screen.findByRole("button", { name: /Continue with Google/i }),
    ).toBeInTheDocument();
    expect(address()).toBe("/auth/jwt/register");
  });
});
