import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  enqueueSnackbar: vi.fn(),
  authState: {
    authenticated: true,
    loading: false,
    method: "jwt",
    initialize: vi.fn(),
    user: {
      id: "user-1",
      email: "owner@example.test",
      organization_role: "Owner",
      onboarding_completed: false,
    },
  },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.axiosGet(...args),
    post: (...args) => mocks.axiosPost(...args),
  },
  endpoints: {
    auth: {
      create_org: "/accounts/create-org/",
      user_onboarding_info: "/accounts/user-onboarding-info/",
    },
    settings: {
      teams: {
        getMemberList: "/accounts/members/",
        inviteMember: "/accounts/invite-member/",
      },
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.authState,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
  usePostLoginPath: () => "/dashboard/develop",
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "",
    currentOrganizationDisplayName: "",
    isReady: true,
  }),
}));

vi.mock("src/auth/aws-marketplace-link", () => ({
  claimPendingAwsMarketplaceLink: vi.fn(() => Promise.resolve("none")),
}));

vi.mock("src/auth/saml-bootstrap", () => ({
  redeemSsoHandoff: vi.fn(),
  replaceLocationWithout: vi.fn(),
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: {
    signUpCompleted: "signUpCompleted",
    setupOrganizationClicked: "setupOrganizationClicked",
    pageView: "pageView",
  },
  PropertyName: {
    email: "email",
    role: "role",
    goals: "goals",
    method: "method",
    click: "click",
    count: "count",
  },
  trackEvent: vi.fn(),
}));

vi.mock("src/sections/omega/shell/flags", () => ({
  isOmegaConsoleEnabled: () => false,
}));

vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProducts: () => ({ statusOf: () => "hidden" }),
}));

vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div data-testid="auth-guard-splash">Loading</div>,
}));

import AuthGuard from "src/auth/guard/auth-guard";
import SetupOrganization from "../setup-org";

function renderSetupOrg(path = "/auth/jwt/setup-org") {
  window.history.replaceState({}, "", path);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <SetupOrganization />
      </BrowserRouter>
    </QueryClientProvider>,
  );
}

describe("setup-org interactive responsiveness and immediate guard render", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    mocks.authState.user = {
      id: "user-1",
      email: "owner@example.test",
      organization_role: "Owner",
      onboarding_completed: false,
    };
    mocks.axiosGet.mockImplementation((url) => {
      if (url === "/accounts/user-onboarding-info/") {
        return Promise.resolve({
          data: { result: { role: "", goals: [], completed: false } },
        });
      }
      if (url === "/accounts/create-org/") {
        return Promise.resolve({
          data: { result: { org_name: "", is_new: true, results: [] } },
        });
      }
      if (url === "/accounts/members/") {
        return Promise.resolve({ data: { result: { results: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });
  });

  it("shows validation feedback when Continue is clicked on step 0 without a role instead of staying silently disabled", async () => {
    renderSetupOrg("/auth/jwt/setup-org");

    const continueBtn = await screen.findByRole("button", {
      name: "Continue",
    });
    expect(continueBtn).not.toBeDisabled();

    fireEvent.click(continueBtn);

    expect(
      await screen.findByText("Please select a role or enter your role"),
    ).toBeTruthy();
    expect(window.location.search).toBe("");
  });

  it("lets users return from step 1 to step 0 and redirects back with validation feedback if submitted without a role", async () => {
    renderSetupOrg("/auth/jwt/setup-org?step=1");

    const backBtn = await screen.findByRole("button", {
      name: "Back to role",
    });
    expect(backBtn).toBeTruthy();

    const continueBtn = screen.getByRole("button", { name: "Continue" });
    expect(continueBtn).not.toBeDisabled();
    fireEvent.click(continueBtn);

    expect(
      await screen.findByText("Please select a role or enter your role"),
    ).toBeTruthy();
    expect(window.location.search).toContain("step=0");
  });

  it("shows inline validation errors on step 2 Continue and omits dead Remove buttons on Owner rows", async () => {
    renderSetupOrg("/auth/jwt/setup-org?step=2");

    const continueBtn = await screen.findByRole("button", {
      name: "Continue",
    });
    await waitFor(() => {
      expect(continueBtn).not.toBeDisabled();
    });

    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();

    fireEvent.click(continueBtn);

    expect(
      await screen.findByText("Organization name is required"),
    ).toBeTruthy();
    expect(mocks.axiosPost).not.toHaveBeenCalled();
  });

  it("renders AuthGuard children immediately on /auth/jwt/setup-org when authenticated without pending handoff", () => {
    window.history.replaceState({}, "", "/auth/jwt/setup-org");
    render(
      <AuthGuard>
        <div data-testid="setup-org-child">Ready immediately</div>
      </AuthGuard>,
    );

    expect(screen.getByTestId("setup-org-child")).toBeTruthy();
    expect(screen.queryByTestId("auth-guard-splash")).toBeNull();
  });

  it("keeps the splash up for a waitlist-gated user outside setup-org", () => {
    mocks.authState.user = {
      ...mocks.authState.user,
      waitlist_status: "waitlisted",
      profiling_step: "role",
    };
    window.history.replaceState({}, "", "/dashboard/develop");
    render(
      <AuthGuard>
        <div data-testid="protected-child">Protected</div>
      </AuthGuard>,
    );

    expect(screen.queryByTestId("protected-child")).toBeNull();
    expect(screen.getByTestId("auth-guard-splash")).toBeTruthy();
  });

  it("keeps the splash up for an org-setup-pending user outside setup-org", () => {
    mocks.authState.user = {
      ...mocks.authState.user,
      org_setup_pending: true,
    };
    window.history.replaceState({}, "", "/dashboard/develop");
    render(
      <AuthGuard>
        <div data-testid="protected-child">Protected</div>
      </AuthGuard>,
    );

    expect(screen.queryByTestId("protected-child")).toBeNull();
    expect(screen.getByTestId("auth-guard-splash")).toBeTruthy();
  });

  it("does not skip the guard check while a sign-in handoff is pending on setup-org", () => {
    sessionStorage.setItem("fai_saml_next", "/dashboard/develop");
    window.history.replaceState({}, "", "/auth/jwt/setup-org");
    render(
      <AuthGuard>
        <div data-testid="setup-org-child">Setup</div>
      </AuthGuard>,
    );

    expect(screen.queryByTestId("setup-org-child")).toBeNull();
    expect(screen.getByTestId("auth-guard-splash")).toBeTruthy();
  });
});
