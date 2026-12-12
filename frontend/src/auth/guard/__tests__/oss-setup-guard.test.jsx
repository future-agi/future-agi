import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";

const mocks = vi.hoisted(() => ({
  authenticated: false,
  isOSS: true,
  isLoading: false,
  isSuccess: true,
  validationDone: false,
}));

vi.mock("react-router-dom", () => ({
  // eslint-disable-next-line react/prop-types
  Navigate: ({ to }) => <div data-testid="navigate-target">{to}</div>,
}));
vi.mock("src/routes/paths", () => ({
  paths: { ossSetup: "/setup" },
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div data-testid="splash" />,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: mocks.authenticated }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: mocks.isOSS,
    isLoading: mocks.isLoading,
    isSuccess: mocks.isSuccess,
  }),
}));
vi.mock("src/sections/oss-first-run/ossFlowState", () => ({
  isValidationDone: () => mocks.validationDone,
}));

import OssSetupGuard from "../oss-setup-guard";

describe("OssSetupGuard", () => {
  beforeEach(() => {
    mocks.authenticated = false;
    mocks.isOSS = true;
    mocks.isLoading = false;
    mocks.isSuccess = true;
    mocks.validationDone = false;
  });

  it("redirects unauthenticated OSS users to /setup before validation", () => {
    render(
      <OssSetupGuard>
        <div>protected</div>
      </OssSetupGuard>,
    );
    expect(screen.getByTestId("navigate-target").textContent).toBe("/setup");
  });

  it("never redirects signed-in users back to /setup", () => {
    mocks.authenticated = true;
    render(
      <OssSetupGuard>
        <div>protected</div>
      </OssSetupGuard>,
    );
    expect(screen.queryByTestId("navigate-target")).toBeNull();
    expect(screen.getByText("protected")).toBeTruthy();
  });
});
