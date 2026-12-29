import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GuestGuard from "../guest-guard";

const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  return { replace, router: { replace, push } };
});

vi.mock("src/routes/hooks", () => ({
  useRouter: () => mocks.router,
}));
vi.mock("src/routes/paths", () => ({
  paths: { dashboard: { root: "/dashboard" } },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ loading: false, authenticated: true }),
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));

function renderAt(path) {
  window.history.replaceState({}, "", path);
  render(
    <GuestGuard>
      <div>guest content</div>
    </GuestGuard>,
  );
}

describe("guest guard waitlist exemption", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("leaves a signed-in user on the waitlist screen", () => {
    renderAt("/auth/jwt/waitlist");

    expect(mocks.replace).not.toHaveBeenCalled();
    expect(screen.getByText("guest content")).toBeInTheDocument();
  });

  it.each([
    "/auth/jwt/unlock-account?token=synthetic-token",
    "/auth/jwt/unlock-account/?token=synthetic-token",
  ])("leaves a signed-in user on the sign-in unlock page at %s", (path) => {
    renderAt(path);

    expect(mocks.replace).not.toHaveBeenCalled();
    expect(screen.getByText("guest content")).toBeInTheDocument();
  });

  it("still sends a signed-in user away from login", () => {
    renderAt("/auth/jwt/login");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard");
  });
});
