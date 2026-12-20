import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { paths } from "src/routes/paths";
import GuestGuard from "src/auth/guard/guest-guard";
import {
  FOREIGN_RETURN_ADDRESSES,
  SAME_SITE_RETURN_ADDRESSES,
} from "src/auth/__tests__/return-address-fixtures";

const mocks = vi.hoisted(() => ({
  router: {
    push: vi.fn(),
    replace: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
    reload: vi.fn(),
  },
}));

vi.mock("src/routes/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useRouter: () => mocks.router,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
}));

const SIGNED_IN = { authenticated: true, loading: false, user: {} };

function openSignInSignedIn(entry) {
  render(
    <AuthContext.Provider value={SIGNED_IN}>
      <MemoryRouter initialEntries={[entry]}>
        <GuestGuard>
          <h1>Sign in</h1>
        </GuestGuard>
      </MemoryRouter>
    </AuthContext.Provider>,
  );
  expect(screen.getByRole("heading", { name: "Sign in" })).toBeInTheDocument();
}

const withReturnTo = (value) =>
  `${paths.auth.jwt.login}?returnTo=${encodeURIComponent(value)}`;

function expectOnlyDefaultLanding(value) {
  expect(mocks.router.replace).toHaveBeenCalledWith(paths.dashboard.root);
  expect(mocks.router.replace).not.toHaveBeenCalledWith(value);
  for (const [destination] of mocks.router.replace.mock.calls) {
    expect(destination).toBe(paths.dashboard.root);
  }
}

describe("a signed-in visit to the sign-in page follows returnTo only on this site", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", paths.auth.jwt.login);
  });

  it.each(FOREIGN_RETURN_ADDRESSES)(
    "goes to the default page instead of %s",
    (_label, value) => {
      openSignInSignedIn(withReturnTo(value));

      expectOnlyDefaultLanding(value);
    },
  );

  it("goes to the default page when the address decodes to a backslash path", () => {
    // Written as it arrives in the address bar: %5C is a backslash once read.
    openSignInSignedIn(`${paths.auth.jwt.login}?returnTo=/%5Cevil.example`);

    expectOnlyDefaultLanding("/\\evil.example");
  });

  it.each(SAME_SITE_RETURN_ADDRESSES)("goes on to %s", (value) => {
    openSignInSignedIn(withReturnTo(value));

    expect(mocks.router.replace).toHaveBeenCalledWith(value);
  });

  it("goes to the default page when no returnTo is given", () => {
    openSignInSignedIn(paths.auth.jwt.login);

    expectOnlyDefaultLanding(null);
  });
});
