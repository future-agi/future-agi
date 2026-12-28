import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, waitFor } from "@testing-library/react";

const mockNavigate = vi.fn();
const mockUseDeploymentMode = vi.fn();
const mockUseOmegaProductStatus = vi.fn();
const mockUseConsoleAccess = vi.fn();

vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
  useLocation: () => ({ pathname: "/", search: "", hash: "", state: null }),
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
  defaultLandingPath,
  landingTarget,
  viewerLandingPath,
} from "../post-login-landing";
import { PRODUCT_STATUS } from "../rollout";
import PostLoginLanding from "../PostLoginLanding";

describe("PostLoginLanding Viewer redirect (OME-1986)", () => {
  beforeEach(() => {
    mockNavigate.mockReset();
    mockUseDeploymentMode.mockReturnValue({ isOSS: false, isLoading: false });
    mockUseOmegaProductStatus.mockReturnValue(PRODUCT_STATUS.ADMITTED);
    mockUseConsoleAccess.mockReturnValue({
      access: CONSOLE_ACCESS.ALLOWED,
      refusedByExchange: false,
      workspaceId: "ws-1",
    });
  });

  it("sends Viewers directly to Observe instead of blocked Omega Console", () => {
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        consoleAccess: CONSOLE_ACCESS.VIEWER,
      }),
    ).toBe(viewerLandingPath());
    expect(viewerLandingPath()).toBe(paths.dashboard.observe);

    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, true, {
        consoleAccess: CONSOLE_ACCESS.VIEWER,
      }),
    ).toBe(paths.dashboard.observe);
  });

  it("sends Operators to Observe too, on cloud and self-hosted", () => {
    for (const isOSS of [false, true]) {
      expect(
        landingTarget(PRODUCT_STATUS.ADMITTED, isOSS, {
          consoleAccess: CONSOLE_ACCESS.OPERATOR,
        }),
      ).toBe(paths.dashboard.observe);
    }
  });

  it("keeps Workspace Members / Admins on Omega Console Chat when admitted", () => {
    expect(
      landingTarget(PRODUCT_STATUS.ADMITTED, false, {
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
      }),
    ).toBe(CONSOLE_CHAT_PATH);
    expect(
      landingTarget(PRODUCT_STATUS.HIDDEN, false, {
        consoleAccess: CONSOLE_ACCESS.ALLOWED,
      }),
    ).toBe(defaultLandingPath(false));
  });

  it("navigates a signed-in Viewer to /dashboard/observe on mount", async () => {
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

  it("navigates a Workspace Member to Console Chat on mount", async () => {
    render(<PostLoginLanding />);

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(CONSOLE_CHAT_PATH, {
        replace: true,
      });
    });
  });
});
