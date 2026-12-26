import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { hasPendingProviderSignIn } from "src/auth/last-auth-method";
import { paths } from "src/routes/paths";
import SSOLogin from "../sso-login";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    auth: { ssoLogin: (email) => `/saml2_auth/idp-login/?email=${email}` },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/sections/auth/signal/use-signal-canvas", () => ({
  default: () => ({ current: null }),
}));

async function submitWorkEmail() {
  const user = userEvent.setup();
  render(<SSOLogin />);
  await user.type(screen.getByLabelText("Work email"), "user@example.com");
  await user.click(screen.getByRole("button", { name: "Continue with SSO" }));
}

describe("SSO page opened directly", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    window.history.replaceState({}, "", paths.auth.jwt.sso);
  });

  it("marks the sign-in as started before leaving for the provider", async () => {
    // A fragment stands in for the provider: jsdom cannot leave the page.
    mocks.get.mockResolvedValueOnce({
      data: { result: { url: "#synthetic-provider" } },
    });

    await submitWorkEmail();

    await waitFor(() =>
      expect(window.location.hash).toBe("#synthetic-provider"),
    );
    expect(hasPendingProviderSignIn()).toBe(true);
  });

  it("marks nothing when the sign-in cannot start", async () => {
    mocks.get.mockRejectedValueOnce({ result: "SSO is not enabled" });

    await submitWorkEmail();

    expect(await screen.findByText("SSO is not enabled")).toBeInTheDocument();
    expect(hasPendingProviderSignIn()).toBe(false);
  });
});
