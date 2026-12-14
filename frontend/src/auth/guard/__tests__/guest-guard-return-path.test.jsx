import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import GuestGuard from "../guest-guard";

const DASHBOARD_ROOT = "/dashboard";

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

function renderGuardAt(returnTo) {
  window.history.replaceState(
    {},
    "",
    `/auth/jwt/login?returnTo=${encodeURIComponent(returnTo)}`,
  );
  render(
    <GuestGuard>
      <div>guest content</div>
    </GuestGuard>,
  );
}

describe("guest guard return path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each(["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"])(
    "keeps navigation inside the app (returnTo=%j)",
    (returnTo) => {
      renderGuardAt(returnTo);

      expect(mocks.replace).toHaveBeenCalledTimes(1);
      expect(mocks.replace).toHaveBeenCalledWith(DASHBOARD_ROOT);
    },
  );

  it("returns to an in-app path", () => {
    renderGuardAt("/dashboard/observe?tab=runs");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/observe?tab=runs");
  });
});
