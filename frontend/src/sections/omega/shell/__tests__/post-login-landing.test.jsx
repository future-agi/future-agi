import React from "react";
import { act, render, renderHook, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { usePostLoginPath } from "src/hooks/useDeploymentMode";

import PostLoginLanding from "../PostLoginLanding";
import { CONSOLE_ACCESS } from "../omega-access";
import {
  CONSOLE_CHAT_PATH,
  GATEWAY_LANDING_PATH,
  OMEGA_LANDING_PATH,
  defaultLandingPath,
  landingTarget,
} from "../post-login-landing";
import { PRODUCT, writeLastProduct } from "../products";
import { OMEGA_PRODUCT, PRODUCT_STATUS } from "../rollout";
import { rolloutQueryClient } from "./rollout-fixtures";
import { ensureWebStorage } from "./test-providers";

const mockOrg = vi.hoisted(() => ({ orgLevel: 15, isReady: true }));
const mockWorkspace = vi.hoisted(() => ({
  wsLevel: 8,
  currentWorkspaceId: "ws-1",
  currentWorkspaceRole: null,
  isReady: true,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mockOrg,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockWorkspace,
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div data-testid="loading" />,
  SplashScreen: () => <div data-testid="loading" />,
}));
// The capabilities request of the "still loading" case never answers.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: vi.fn(() => new Promise(() => {})) },
  };
});

ensureWebStorage();

const withMode = (client, mode) => {
  client.setQueryData(["deployment-info"], { data: { result: { mode } } });
  return client;
};

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname}</div>;
}

function land(client, user = { id: "user-1" }) {
  return render(
    <AuthContext.Provider
      value={{ user, authenticated: Boolean(user), loading: false }}
    >
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[OMEGA_LANDING_PATH]}>
          <Where />
          <Routes>
            <Route path={OMEGA_LANDING_PATH} element={<PostLoginLanding />} />
            <Route path="*" element={<div data-testid="landed" />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
  mockOrg.orgLevel = 15;
  mockOrg.isReady = true;
  mockWorkspace.wsLevel = 8;
  mockWorkspace.currentWorkspaceId = "ws-1";
  mockWorkspace.currentWorkspaceRole = null;
  mockWorkspace.isReady = true;
});
afterEach(() => vi.unstubAllEnvs());

describe("where the landing route goes", () => {
  it("defaults to Future AGI when unset and opens Console Chat only when remembered, admitted, and allowed", () => {
    expect(CONSOLE_CHAT_PATH).toBe("/dashboard/console/chat");
    expect(OMEGA_LANDING_PATH).toBe("/dashboard/home");
    expect(GATEWAY_LANDING_PATH).toBe("/dashboard/gateway");

    // Default (first visit / unset) never opens Omega Console even when admitted.
    expect(landingTarget(PRODUCT_STATUS.ADMITTED, false)).toBe(
      "/dashboard/falcon-ai",
    );
    expect(landingTarget(PRODUCT_STATUS.ADMITTED, true)).toBe(
      "/dashboard/get-started",
    );
    // Fast path: unset / Future AGI / AI Gateway do not wait on Console loading.
    expect(landingTarget(PRODUCT_STATUS.LOADING, false)).toBe(
      "/dashboard/falcon-ai",
    );
    expect(
      landingTarget(PRODUCT_STATUS.LOADING, false, {
        lastProduct: PRODUCT.FUTURE_AGI,
      }),
    ).toBe("/dashboard/falcon-ai");
    expect(
      landingTarget(PRODUCT_STATUS.LOADING, false, {
        lastProduct: PRODUCT.AI_GATEWAY,
      }),
    ).toBe("/dashboard/gateway");

    // Remembered Omega Console waits while contexts have not settled (even if a
    // cached role looks allowed) and fails closed if settled with UNKNOWN access.
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
        accessSettled: false,
      }),
    ).toBeNull();
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.UNKNOWN,
        accessSettled: false,
      }),
    ).toBeNull();
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.UNKNOWN,
        accessSettled: true,
      }),
    ).toBe("/dashboard/falcon-ai");
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
      }),
    ).toBe("/dashboard/falcon-ai");
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
      }),
    ).toBe(CONSOLE_CHAT_PATH);
    expect(
      landingTarget(PRODUCT_STATUS.LOADING, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
      }),
    ).toBeNull();
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
        omegaEnabled: false,
      }),
    ).toBe("/dashboard/falcon-ai");
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, true, {
        lastProduct: PRODUCT.OMEGA_CONSOLE,
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
        noGateway: true,
      }),
    ).toBe("/dashboard/get-started");

    for (const status of [
      PRODUCT_STATUS.PAUSED,
      PRODUCT_STATUS.HIDDEN,
      PRODUCT_STATUS.UNAVAILABLE,
    ]) {
      expect(
        landingTarget(status, true, {
          lastProduct: PRODUCT.OMEGA_CONSOLE,
          consoleAccess: CONSOLE_ACCESS.ALLOWED,
        }),
      ).toBe("/dashboard/get-started");
      expect(
        landingTarget(status, false, {
          lastProduct: PRODUCT.OMEGA_CONSOLE,
          consoleAccess: CONSOLE_ACCESS.ALLOWED,
        }),
      ).toBe("/dashboard/falcon-ai");
    }
    expect(defaultLandingPath(true)).toBe("/dashboard/get-started");
  });

  it("sign-in goes to the landing route when user ID is not yet known with Omega on, and redirectUrl always wins", () => {
    const client = withMode(new QueryClient(), "oss");
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    expect(
      renderHook(() => usePostLoginPath(), { wrapper }).result.current,
    ).toBe("/dashboard/home");
    localStorage.setItem(
      "redirectUrl",
      "/dashboard/deployments/dep-0123456789abcdef",
    );
    expect(
      renderHook(() => usePostLoginPath(), { wrapper }).result.current,
    ).toBe("/dashboard/deployments/dep-0123456789abcdef");
    localStorage.removeItem("redirectUrl");
    vi.stubEnv("VITE_OMEGA_CONSOLE", "");
    expect(
      renderHook(() => usePostLoginPath(), { wrapper }).result.current,
    ).toBe("/dashboard/get-started");
  });
});

describe("the landing route", () => {
  it("defaults to Future AGI on first visit even when Omega Console is admitted", async () => {
    const cloud = land(withMode(rolloutQueryClient(), "ee"));
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
    expect(localStorage.getItem("initial-render")).toBe("done");
    cloud.unmount();

    localStorage.clear();
    land(withMode(rolloutQueryClient(), "oss"));
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/get-started",
    );
  });

  it("moves a returning Omega Console user in an admitted workspace to Console Chat", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    land(withMode(rolloutQueryClient(), "oss"), { id: "user-1" });
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/console/chat",
    );
    // The Console route's own AuthGuard must not send the person back here.
    expect(localStorage.getItem("initial-render")).toBe("done");
  });

  it("waits on the loading screen while workspace context is still hydrating for a returning Omega Console user", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    mockWorkspace.isReady = false;
    land(withMode(rolloutQueryClient(), "ee"), { id: "user-1" });
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(screen.getByTestId("loading")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("/dashboard/home");
  });

  it("fails closed to Future AGI when contexts settle with no workspace seat for a returning Omega Console Member", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    mockOrg.orgLevel = 3;
    mockOrg.isReady = true;
    mockWorkspace.wsLevel = null;
    mockWorkspace.isReady = true;
    land(withMode(rolloutQueryClient(), "ee"), { id: "user-1" });
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
  });

  it("fails closed to Future AGI under AUTO mode when the gateway probe has not answered (IDLE)", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "");
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    land(withMode(rolloutQueryClient(), "ee"), { id: "user-1" });
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
  });

  it("moves a returning AI Gateway user straight to AI Gateway without waiting for Omega capabilities", async () => {
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    const pendingClient = withMode(
      new QueryClient({ defaultOptions: { queries: { retry: false } } }),
      "ee",
    );
    land(pendingClient, { id: "user-1" });
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("/dashboard/gateway");
  });

  it("moves a first-visit or Future AGI user immediately without waiting for Omega capabilities", async () => {
    const pendingClient = withMode(
      new QueryClient({ defaultOptions: { queries: { retry: false } } }),
      "ee",
    );
    land(pendingClient, { id: "user-1" });
    expect(await screen.findByTestId("landed")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
  });

  it("isolates remembered sections between two users on the same browser", async () => {
    writeLastProduct("user-a", PRODUCT.OMEGA_CONSOLE);
    writeLastProduct("user-b", PRODUCT.AI_GATEWAY);

    const viewA = land(withMode(rolloutQueryClient(), "ee"), { id: "user-a" });
    await screen.findByTestId("landed");
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/console/chat",
    );
    viewA.unmount();

    const viewB = land(withMode(rolloutQueryClient(), "ee"), { id: "user-b" });
    await screen.findByTestId("landed");
    expect(screen.getByTestId("where")).toHaveTextContent("/dashboard/gateway");
    viewB.unmount();

    land(withMode(rolloutQueryClient(), "ee"), { id: "user-c" });
    await screen.findByTestId("landed");
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
  });

  it("sends a returning Omega Console user to Future AGI when Console is not admitted or paused", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    const hidden = land(
      withMode(
        rolloutQueryClient({
          admitted: [OMEGA_PRODUCT.SANDBOXES, OMEGA_PRODUCT.DEPLOYMENTS],
        }),
        "ee",
      ),
      { id: "user-1" },
    );
    await screen.findByTestId("landed");
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
    hidden.unmount();

    land(
      withMode(rolloutQueryClient({ paused: [OMEGA_PRODUCT.CONSOLE] }), "oss"),
      { id: "user-1" },
    );
    await screen.findByTestId("landed");
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/get-started",
    );
  });

  it("waits on the loading screen only when the user's last section is Omega Console and capabilities are pending", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    const client = withMode(
      new QueryClient({ defaultOptions: { queries: { retry: false } } }),
      "oss",
    );
    land(client, { id: "user-1" });
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(screen.getByTestId("loading")).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("/dashboard/home");
    expect(localStorage.getItem("initial-render")).toBeNull();
  });
});
