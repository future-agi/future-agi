import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import OssSetupGuard from "../oss-setup-guard";
// Loaded here, a slow machine does not have to do it while a test waits.
import "src/sections/auth/jwt/signup-unreachable";

const state = vi.hoisted(() => ({
  authenticated: false,
  isOSS: true,
  accountExists: false,
  publicSignupOpen: false,
  isLoading: false,
  isSuccess: true,
  validationDone: false,
  redirectTo: null,
  refetch: vi.fn(),
}));

vi.mock("react-router-dom", () => ({
  Navigate: ({ to }) => {
    state.redirectTo = to;
    return null;
  },
}));

vi.mock("src/routes/paths", () => ({
  paths: {
    ossSetup: "/setup",
    auth: { jwt: { login: "/auth/jwt/login" } },
  },
}));

vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>Loading</div>,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: state.authenticated }),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: state.isOSS,
    accountExists: state.accountExists,
    publicSignupOpen: state.publicSignupOpen,
    isLoading: state.isLoading,
    isSuccess: state.isSuccess,
    refetch: state.refetch,
  }),
}));

vi.mock("src/sections/oss-first-run/ossFlowState", () => ({
  isValidationDone: () => state.validationDone,
}));

beforeEach(() => {
  state.authenticated = false;
  state.isOSS = true;
  state.accountExists = false;
  state.publicSignupOpen = false;
  state.isLoading = false;
  state.isSuccess = true;
  state.validationDone = false;
  state.redirectTo = null;
});

describe("OssSetupGuard", () => {
  it("never redirects signed-in users back to /setup", () => {
    state.authenticated = true;
    render(
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>,
    );
    expect(state.redirectTo).toBeNull();
    expect(screen.getByText("Register Form")).toBeTruthy();
  });

  it("redirects /register to login on self-hosted installs once an owner exists", () => {
    state.accountExists = true;
    render(
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>,
    );
    expect(state.redirectTo).toBe("/auth/jwt/login");
    expect(screen.queryByText("Register Form")).toBeNull();
  });

  it("shows the form without the first-run checks while the operator keeps sign-up open", () => {
    state.accountExists = true;
    state.publicSignupOpen = true;
    render(
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>,
    );
    expect(state.redirectTo).toBeNull();
    expect(screen.getByText("Register Form")).toBeTruthy();
  });

  it("redirects to /setup on a fresh self-hosted install before preflight", () => {
    render(
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>,
    );
    expect(state.redirectTo).toBe("/setup");
  });

  it("allows first-owner registration once preflight has completed", () => {
    state.validationDone = true;
    render(
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>,
    );
    expect(state.redirectTo).toBeNull();
    expect(screen.getByText("Register Form")).toBeTruthy();
  });

  it("shows no form while the server does not answer, and asks again when the visitor wants", async () => {
    state.isSuccess = false;
    let answer;
    state.refetch.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const page = (
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>
    );
    const { rerender } = render(page);
    expect(
      await screen.findByText(/Unable to reach the server/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("Register Form")).toBeNull();
    expect(state.refetch).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    state.isLoading = true;
    rerender(page);
    expect(screen.getByRole("button", { name: "Try again" })).toBeDisabled();
    expect(state.refetch).toHaveBeenCalledTimes(1);

    Object.assign(state, {
      isLoading: false,
      isSuccess: true,
      validationDone: true,
    });
    answer();
    expect(await screen.findByText("Register Form")).toBeInTheDocument();
  });

  it("allows registration on cloud deployments", () => {
    state.isOSS = false;
    state.accountExists = true;
    render(
      <OssSetupGuard>
        <div>Register Form</div>
      </OssSetupGuard>,
    );
    expect(state.redirectTo).toBeNull();
    expect(screen.getByText("Register Form")).toBeTruthy();
  });
});
