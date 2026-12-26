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

function makeClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
}

describe("OAuth sign-in provider visibility", () => {
  beforeEach(() => {
    mockAxiosGet.mockReset();
  });

  it("exposes oauthProviders flags from deployment-info", async () => {
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "ee",
          oauth_providers: { google: true, github: false },
        },
      },
    });
    const { result } = renderHook(() => useDeploymentMode(), {
      wrapper: makeWrapper(makeClient()),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.oauthProviders).toEqual({
      google: true,
      github: false,
    });
  });

  it("hides Google and GitHub buttons on login when neither provider is configured", async () => {
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "ee",
          oauth_providers: { google: false, github: false },
        },
      },
    });
    render(<JwtLoginView />, { wrapper: makeWrapper(makeClient()) });
    await waitFor(() => {
      expect(
        screen.queryByRole("button", { name: /Continue with Google/i })
      ).not.toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: /Continue with GitHub/i })
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Continue with SSO\/SAML/i })
    ).toBeInTheDocument();
  });

  it("hides only the unconfigured provider button on login", async () => {
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "cloud",
          oauth_providers: { google: true, github: false },
        },
      },
    });
    render(<JwtLoginView />, { wrapper: makeWrapper(makeClient()) });
    await waitFor(() => {
      expect(
        screen.queryByRole("button", { name: /Continue with GitHub/i })
      ).not.toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: /Continue with Google/i })
    ).toBeInTheDocument();
  });

  it("hides Google and GitHub buttons on register when neither provider is configured", async () => {
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "ee",
          oauth_providers: { google: false, github: false },
        },
      },
    });
    render(<JwtRegisterView />, { wrapper: makeWrapper(makeClient()) });
    await waitFor(() => {
      expect(
        screen.queryByRole("button", { name: /Continue with Google/i })
      ).not.toBeInTheDocument();
    });
    expect(
      screen.queryByRole("button", { name: /Continue with GitHub/i })
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Continue with SSO\/SAML/i })
    ).toBeInTheDocument();
  });

  it("shows both buttons when deployment-info omits oauth_providers for backward compatibility", async () => {
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          mode: "cloud",
        },
      },
    });
    render(<JwtRegisterView />, { wrapper: makeWrapper(makeClient()) });
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /Continue with Google/i })
      ).toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: /Continue with GitHub/i })
    ).toBeInTheDocument();
  });
});
