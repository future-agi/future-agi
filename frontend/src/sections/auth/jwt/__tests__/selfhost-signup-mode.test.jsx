/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

const mockAxiosGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockAxiosGet(...args),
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
    login: vi.fn(),
    register: vi.fn(),
    marketplaceRegister: vi.fn(),
  }),
}));

vi.mock("src/components/snackbar", () => ({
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

import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import JwtLoginView from "../jwt-login-view";
import JwtRegisterView from "../jwt-register-view";

function makeWrapper(client) {
  return function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    );
  };
}

describe("self-hosted signup mode UI", () => {
  beforeEach(() => {
    mockAxiosGet.mockReset();
  });

  it("exposes publicSignupOpen from deployment-info", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "oss",
          account_exists: true,
          public_signup_open: true,
        },
      },
    });
    const { result } = renderHook(() => useDeploymentMode(), {
      wrapper: makeWrapper(client),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.isOSS).toBe(true);
    expect(result.current.accountExists).toBe(true);
    expect(result.current.publicSignupOpen).toBe(true);
  });

  it("hides login sign-up link when OSS account exists and public signup is closed", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "oss",
          account_exists: true,
          public_signup_open: false,
        },
      },
    });
    const Wrapper = makeWrapper(client);
    render(
      <Wrapper>
        <JwtLoginView />
      </Wrapper>,
    );
    expect(
      await screen.findByText(
        /Ask your workspace admin for an invite/i,
      ),
    ).toBeInTheDocument();
  });

  it("shows login sign-up link when operator enables public_signup_open", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "oss",
          account_exists: true,
          public_signup_open: true,
        },
      },
    });
    const Wrapper = makeWrapper(client);
    render(
      <Wrapper>
        <JwtLoginView />
      </Wrapper>,
    );
    await waitFor(() =>
      expect(screen.queryByText(/Ask your workspace admin for an invite/i)).toBeNull(),
    );
    expect(screen.getByText(/Create an account/i)).toBeInTheDocument();
  });

  it("shows closed-signup notice on register page when OSS signup is closed", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "oss",
          account_exists: true,
          public_signup_open: false,
        },
      },
    });
    const Wrapper = makeWrapper(client);
    render(
      <Wrapper>
        <JwtRegisterView />
      </Wrapper>,
    );
    expect(await screen.findByText(/Sign-up is closed/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Create account/i })).toBeNull();
  });

  it("renders registration form when operator enables public_signup_open", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "oss",
          account_exists: true,
          public_signup_open: true,
        },
      },
    });
    const Wrapper = makeWrapper(client);
    render(
      <Wrapper>
        <JwtRegisterView />
      </Wrapper>,
    );
    expect(
      await screen.findByRole("button", { name: /Create account/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Sign-up is closed/i)).toBeNull();
  });
});
