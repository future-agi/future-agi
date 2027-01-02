import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, waitFor } from "@testing-library/react";

const mockNavigate = vi.fn();
const mockUseDeploymentMode = vi.fn();
const mockUseOmegaProductStatus = vi.fn();
const mockUseConsoleAccess = vi.fn();
const mockUseAuthContext = vi.fn();
const mockUseOrganization = vi.fn();
const mockUseWorkspace = vi.fn();

vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
  useLocation: () => ({ pathname: "/", search: "", hash: "", state: null }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockUseAuthContext(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mockUseOrganization(),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockUseWorkspace(),
}));

vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => null,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mockUseDeploymentMode(),
}));

vi.mock("../useOmegaProducts", () => ({
  useOmegaProductStatus: (...args) => mockUseOmegaProductStatus(...args),
}));

vi.mock("../omega-access", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useConsoleAccess: () => mockUseConsoleAccess(),
  };
});

import { paths } from "src/routes/paths";
import { CONSOLE_ACCESS } from "../omega-access";
import {
  CONSOLE_CHAT_PATH,
  GATEWAY_LANDING_PATH,
  defaultLandingPath,
  landingTarget,
  viewerLandingPath,
} from "../post-login-landing";
import { PRODUCT, writeLastProduct } from "../products";
import { PRODUCT_STATUS } from "../rollout";
import PostLoginLanding from "../PostLoginLanding";
import { ensureWebStorage } from "./test-providers";

ensureWebStorage();

describe("PostLoginLanding default and last-section routing", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    mockNavigate.mockReset();
    mockUseAuthContext.mockReturnValue({
      user: { id: "user-1" },
      loading: false,
      authenticated: true,
    });
    mockUseDeploymentMode.mockReturnValue({ isOSS: false, isLoading: false });
    mockUseOmegaProductStatus.mockReturnValue(PRODUCT_STATUS.ADMITTED);
    mockUseConsoleAccess.mockReturnValue({
      access: CONSOLE_ACCESS.ALLOWED,
      refusedByExchange: false,
      workspaceId: "ws-1",
    });
    mockUseOrganization.mockReturnValue({ isReady: true });
    mockUseWorkspace.mockReturnValue({ isReady: true });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("sends Viewers directly to Observe when their last section is Omega Console", () => {
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        consoleAccess: CONSOLE_ACCESS.VIEWER,
        lastProduct: PRODUCT.OMEGA_CONSOLE,
      }),
    ).toBe(viewerLandingPath());
    expect(viewerLandingPath()).toBe(paths.dashboard.observe);

    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, true, {
        consoleAccess: CONSOLE_ACCESS.VIEWER,
        lastProduct: PRODUCT.OMEGA_CONSOLE,
      }),
    ).toBe(paths.dashboard.observe);
  });

  it("sends Operators to Observe too when their last section is Omega Console", () => {
    for (const isOSS of [false, true]) {
      expect(
        landingTarget(PRODUCT_STATUS.ADMITTED, isOSS, {
          consoleAccess: CONSOLE_ACCESS.OPERATOR,
          lastProduct: PRODUCT.OMEGA_CONSOLE,
        }),
      ).toBe(paths.dashboard.observe);
    }
  });

  it("defaults to Future AGI when no last section is set, even when admitted to Omega Console", () => {
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
      }),
    ).toBe(defaultLandingPath(false));
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, true, {
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
      }),
    ).toBe(defaultLandingPath(true));
  });

  it("opens Console Chat for admitted Workspace Members whose last section is Omega Console, else fails closed", () => {
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
        lastProduct: PRODUCT.OMEGA_CONSOLE,
      }),
    ).toBe(CONSOLE_CHAT_PATH);
    expect(
      landingTarget(PRODUCT_STATUS.HIDDEN, false, {
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
        lastProduct: PRODUCT.OMEGA_CONSOLE,
      }),
    ).toBe(defaultLandingPath(false));
  });

  it("navigates a first-visit Workspace Member to Future AGI on mount", async () => {
    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(defaultLandingPath(false), {
        replace: true,
      });
    });
  });

  it("navigates a signed-in Viewer with remembered Omega Console to /dashboard/observe on mount", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    mockUseConsoleAccess.mockReturnValue({
      access: CONSOLE_ACCESS.VIEWER,
      refusedByExchange: false,
      workspaceId: "ws-1",
    });

    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(paths.dashboard.observe, {
        replace: true,
      });
    });
  });

  it("navigates an admitted Workspace Member with remembered Omega Console to Console Chat on mount", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(CONSOLE_CHAT_PATH, {
        replace: true,
      });
    });
  });

  it("fails closed to Future AGI when remembered Omega Console is turned off", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");

    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(defaultLandingPath(false), {
        replace: true,
      });
    });
  });

  it("waits rather than navigating while workspace role context is not ready even if a cached role looks allowed", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    mockUseWorkspace.mockReturnValue({ isReady: false });

    render(<PostLoginLanding />);
    await new Promise((resolve) => setTimeout(resolve, 30));

    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("fails closed to Future AGI once org and workspace contexts settle with UNKNOWN access", async () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    mockUseConsoleAccess.mockReturnValue({
      access: CONSOLE_ACCESS.UNKNOWN,
      refusedByExchange: false,
      workspaceId: null,
    });

    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(defaultLandingPath(false), {
        replace: true,
      });
    });
  });

  it("navigates straight to AI Gateway without waiting on Omega capabilities loading", async () => {
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    mockUseOmegaProductStatus.mockReturnValue(PRODUCT_STATUS.LOADING);

    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(GATEWAY_LANDING_PATH, {
        replace: true,
      });
    });
  });
});
