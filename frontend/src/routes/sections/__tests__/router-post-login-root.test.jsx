import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  SERVICE_UNAVAILABLE_TITLE,
  TOO_MANY_REQUESTS_TITLE,
} from "src/auth/startup-wait";
import { paths } from "src/routes/paths";
import { PRODUCT, writeLastProduct } from "src/sections/omega/shell/products";
import axios from "src/utils/axios";
import Router from "../index";

// The real Router and the real post-login path hook, fed a cached
// deployment-info response. Only the guards and the dashboard layout are
// stubbed, so the test shows which URL the root route ends on.
const authState = {
  user: { id: "user-1", organization_role: "Owner" },
  authenticated: true,
  unauthenticated: false,
  loading: false,
};

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return Object.fromEntries(Object.keys(actual).map((name) => [name, pass]));
});
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => children ?? <Outlet />,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/pages/dashboard/get-started/GetStarted", () => ({
  default: () => null,
}));
vi.mock("src/pages/dashboard/falcon-ai/FalconAI", () => ({
  default: () => null,
}));
vi.mock("src/pages/dashboard/gateway/GatewayOverview", () => ({
  default: () => null,
}));
vi.mock("src/sections/gateway/context/GatewayContext", () => ({
  GatewayProvider: () => <Outlet />,
}));
vi.mock("src/sections/gateway/components/GatewayGuard", () => ({
  default: () => <Outlet />,
}));
vi.mock("src/pages/auth/jwt/login", () => ({
  default: () => null,
}));

function CurrentUrl() {
  return <p data-testid="url">{useLocation().pathname}</p>;
}

function renderRootAs(mode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (mode !== null) {
    client.setQueryData(["deployment-info"], { data: { result: { mode } } });
  }
  return render(
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <MemoryRouter initialEntries={["/"]}>
          <Router />
          <CurrentUrl />
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

describe("Router root with a stored post-login path", () => {
  beforeEach(() => {
    localStorage.clear();
    // Self-hosted first-run checks already passed.
    localStorage.setItem("oss_validation_done", "true");
    authState.user = { id: "user-1", organization_role: "Owner" };
    authState.authenticated = true;
    authState.unauthenticated = false;
    authState.loading = false;
    delete authState.startupWait;
    delete authState.startupUnavailable;
    delete authState.retryStartup;
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it.each(["/dashboard/falcon-ai", "/Dashboard/Falcon-AI/abc"])(
    "lands on get-started for a stored Falcon AI page on self-hosted (stored=%j)",
    async (stored) => {
      localStorage.setItem("redirectUrl", stored);
      renderRootAs("oss");

      expect(
        await screen.findByText(
          paths.dashboard.getstarted,
          {},
          { timeout: 5000 },
        ),
      ).toBeTruthy();
      // The root route only reads the stored value.
      expect(localStorage.getItem("redirectUrl")).toBe(stored);
    },
  );

  it("opens the signed-in user's remembered AI Gateway section from / even when Omega Console is off", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    renderRootAs("cloud");

    expect(
      await screen.findByText(
        paths.dashboard.gateway.root,
        {},
        { timeout: 5000 },
      ),
    ).toBeTruthy();
  });

  it("holds / on SplashScreen while auth startup is still loading so the remembered section is not bypassed", () => {
    authState.user = null;
    authState.authenticated = false;
    authState.unauthenticated = false;
    authState.loading = true;
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderRootAs("cloud");

    expect(screen.getByTestId("url")).toHaveTextContent(/^\/$/);
  });

  it("shows the 5xx recovery screen with Retry now right at / without redirecting away", () => {
    authState.user = null;
    authState.authenticated = false;
    authState.unauthenticated = false;
    authState.loading = true;
    authState.startupUnavailable = { waitMs: 5000, retrying: false };
    authState.retryStartup = vi.fn();
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderRootAs("cloud");

    expect(screen.getByTestId("url")).toHaveTextContent(/^\/$/);
    expect(screen.getByText(SERVICE_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry now" }),
    ).toBeInTheDocument();
    delete authState.startupUnavailable;
    delete authState.retryStartup;
  });

  it("shows the 429 recovery status right at / without redirecting away", () => {
    authState.user = null;
    authState.authenticated = false;
    authState.unauthenticated = false;
    authState.loading = true;
    authState.startupWait = 5000;
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderRootAs("cloud");

    expect(screen.getByTestId("url")).toHaveTextContent(/^\/$/);
    expect(screen.getByText(TOO_MANY_REQUESTS_TITLE)).toBeInTheDocument();
    delete authState.startupWait;
  });

  it("still shows the 5xx recovery screen at / even while deployment-info is still loading", () => {
    vi.spyOn(axios, "get").mockImplementation(() => new Promise(() => {}));
    authState.user = null;
    authState.authenticated = false;
    authState.unauthenticated = false;
    authState.loading = true;
    authState.startupUnavailable = { waitMs: 5000, retrying: false };
    authState.retryStartup = vi.fn();
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderRootAs(null);

    expect(screen.getByTestId("url")).toHaveTextContent(/^\/$/);
    expect(screen.getByText(SERVICE_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry now" }),
    ).toBeInTheDocument();
  });

  it("still shows the 429 recovery screen at / even while deployment-info is still loading", () => {
    vi.spyOn(axios, "get").mockImplementation(() => new Promise(() => {}));
    authState.user = null;
    authState.authenticated = false;
    authState.unauthenticated = false;
    authState.loading = true;
    authState.startupWait = 5000;
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderRootAs(null);

    expect(screen.getByTestId("url")).toHaveTextContent(/^\/$/);
    expect(screen.getByText(TOO_MANY_REQUESTS_TITLE)).toBeInTheDocument();
  });

  it("sends a signed-out visitor on / directly to sign-in without a default returnTo", async () => {
    authState.user = null;
    authState.authenticated = false;
    authState.unauthenticated = true;
    authState.loading = false;

    renderRootAs("cloud");

    expect(
      await screen.findByText(paths.auth.jwt.login, {}, { timeout: 5000 }),
    ).toBeTruthy();
  });
});
