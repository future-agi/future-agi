import React from "react";
import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  deploymentMode: {
    isOSS: false,
    isCloud: false,
    isSuccess: false,
    isLoading: true,
  },
  initGoogleAnalytics: vi.fn(),
}));

vi.mock("src/utils/googleAnalytics", () => ({
  initGoogleAnalytics: (...args) => mocks.initGoogleAnalytics(...args),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: null, authenticated: false, loading: false }),
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return Object.fromEntries(Object.keys(actual).map((name) => [name, pass]));
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mocks.deploymentMode,
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/sections/omega/shell/useOmegaConsole", () => ({
  useOmegaConsole: () => ({ enabled: false, pending: false }),
}));
vi.mock("src/pages/auth/jwt/login", () => ({
  default: () => <div data-testid="login-page-rendered">Login form ready</div>,
}));
vi.mock("src/pages/auth/jwt/register", () => ({
  default: () => (
    <div data-testid="register-page-rendered">Register form ready</div>
  ),
}));
vi.mock("src/pages/auth/jwt/unlock-account", () => ({
  default: () => (
    <div data-testid="unlock-account-page-rendered">Unlock page ready</div>
  ),
}));
vi.mock("src/sections/auth/jwt/setup-org", () => ({
  default: () => (
    <div data-testid="setup-org-page-rendered">Setup org ready</div>
  ),
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div data-testid="splash-screen">Loading...</div>,
  LoadingScreen: () => <div data-testid="loading-screen">Loading...</div>,
}));

import Router from "../index";
import { preloadAuthRouteForPath } from "../auth";

const renderAt = (url) =>
  render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[url]}>
        <Router />
      </MemoryRouter>
    </HelmetProvider>,
  );

describe("Router auth fast path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.deploymentMode = {
      isOSS: false,
      isCloud: false,
      isSuccess: false,
      isLoading: true,
    };
  });

  it("renders /auth/jwt/login immediately without blocking on deployment-info while still deferring GA", async () => {
    renderAt("/auth/jwt/login");

    expect(await screen.findByTestId("login-page-rendered")).toBeTruthy();
    expect(screen.queryByTestId("splash-screen")).toBeNull();
    expect(mocks.initGoogleAnalytics).not.toHaveBeenCalled();
  });

  it("opens the emailed sign-in unlock link on its own page", async () => {
    renderAt("/auth/jwt/unlock-account?token=synthetic-token");

    expect(
      await screen.findByTestId("unlock-account-page-rendered"),
    ).toBeTruthy();
  });

  it("still holds dashboard routes behind SplashScreen while deployment-info is loading", () => {
    renderAt("/dashboard/settings/pricing?upgrade=success");

    expect(screen.getByTestId("splash-screen")).toBeTruthy();
    expect(mocks.initGoogleAnalytics).not.toHaveBeenCalled();
  });

  it("preloads only matching auth route chunks on demand", async () => {
    expect(preloadAuthRouteForPath("/dashboard/develop")).toBeNull();
    const loginPreload = preloadAuthRouteForPath("/auth/jwt/login");
    const registerPreload = preloadAuthRouteForPath("/auth/jwt/register");
    const setupOrgPreload = preloadAuthRouteForPath("/auth/jwt/setup-org");
    const bareSetupOrgPreload = preloadAuthRouteForPath("/setup-org");
    expect(loginPreload).toBeInstanceOf(Promise);
    expect(registerPreload).toBeInstanceOf(Promise);
    expect(setupOrgPreload).toBeInstanceOf(Promise);
    expect(bareSetupOrgPreload).toBeInstanceOf(Promise);
    await Promise.all([
      loginPreload,
      registerPreload,
      setupOrgPreload,
      bareSetupOrgPreload,
    ]);
  });

  it("redirects /auth/signup to /auth/jwt/register while preserving query parameters", async () => {
    mocks.deploymentMode = {
      isOSS: false,
      isCloud: true,
      isSuccess: true,
      isLoading: false,
    };
    let observedLocation = null;
    function LocationProbe() {
      observedLocation = useLocation();
      return null;
    }

    render(
      <HelmetProvider>
        <MemoryRouter initialEntries={["/auth/signup?utm_source=email#start"]}>
          <LocationProbe />
          <Router />
        </MemoryRouter>
      </HelmetProvider>,
    );

    expect(await screen.findByTestId("register-page-rendered")).toBeTruthy();
    expect(observedLocation?.pathname).toBe("/auth/jwt/register");
    expect(observedLocation?.search).toBe("?utm_source=email");
    expect(observedLocation?.hash).toBe("#start");
    expect(preloadAuthRouteForPath("/auth/signup")).toBeInstanceOf(Promise);
  });
});
