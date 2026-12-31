import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

const auth = vi.hoisted(() => ({ value: {} }));

vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth.value }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import TwoFactorBanner from "../TwoFactorBanner";

const PROFILE = "/dashboard/settings/profile-settings";
const DAY = 24 * 60 * 60 * 1000;

// user-info as the server answers it for an organization that requires 2FA.
const userWith = ({ graceEndsInDays, has2fa = false }) => ({
  id: "user-1",
  has_2fa_enabled: has2fa,
  ...(has2fa
    ? {}
    : {
        org_2fa_required: true,
        org_2fa_grace_ends_at: new Date(
          Date.now() + graceEndsInDays * DAY,
        ).toISOString(),
      }),
});

// The axios client sends this event for every 403 `2fa_required`.
const refuse = () =>
  act(() => {
    window.dispatchEvent(new CustomEvent("2fa-enforcement-block"));
  });

function Where() {
  return <div data-testid="where">{useLocation().pathname}</div>;
}

let queryClient;
const tree = (path) => (
  <ThemeProvider theme={createTheme()}>
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <TwoFactorBanner />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>
  </ThemeProvider>
);

const overlay = () => screen.queryByText("Two-factor authentication required");

describe("TwoFactorBanner", () => {
  beforeEach(() => {
    sessionStorage.clear();
    queryClient = new QueryClient();
    vi.spyOn(queryClient, "invalidateQueries");
    auth.value = {
      user: userWith({ graceEndsInDays: -1 }),
      logout: vi.fn(),
      refreshUser: vi.fn(() => Promise.resolve()),
    };
  });

  it("covers the app after the grace period and leads to the setup", () => {
    render(tree("/dashboard/develop"));
    refuse();
    expect(overlay()).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Set up 2FA" }));

    expect(screen.getByTestId("where")).toHaveTextContent(PROFILE);
    expect(overlay()).not.toBeInTheDocument();
  });

  it.each([
    ["the grace period is over", userWith({ graceEndsInDays: -1 })],
    [
      "there is no grace period",
      { id: "user-1", has_2fa_enabled: false, org_2fa_required: true },
    ],
  ])("covers the app before any refusal when %s", (_name, user) => {
    auth.value.user = user;
    render(tree("/dashboard/develop"));

    expect(overlay()).toBeInTheDocument();
  });

  it("asks for the setup on the Profile page before any refusal", () => {
    render(tree(PROFILE));

    expect(overlay()).not.toBeInTheDocument();
    expect(screen.getByTestId("two-factor-setup-required")).toHaveTextContent(
      /Set up an authenticator app or a passkey below/,
    );
  });

  it("shows nothing once the user has a second factor", () => {
    auth.value.user = {
      ...userWith({ graceEndsInDays: -1 }),
      has_2fa_enabled: true,
    };
    render(tree("/dashboard/develop"));

    expect(overlay()).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("asks the server when the stored user still has a policy turned off since", async () => {
    auth.value.refreshUser.mockResolvedValue({
      id: "user-1",
      has_2fa_enabled: false,
    });
    await act(async () => render(tree("/dashboard/develop")));

    expect(auth.value.refreshUser).toHaveBeenCalledTimes(1);
    expect(overlay()).not.toBeInTheDocument();
  });

  it("never covers the Profile page, however many requests are refused there", () => {
    render(tree(PROFILE));
    refuse();
    refuse();

    expect(overlay()).not.toBeInTheDocument();
    expect(screen.getByTestId("two-factor-setup-required")).toHaveTextContent(
      /authenticator app or a passkey/,
    );
  });

  it("ends the block without a reload once a second factor is set up", () => {
    const view = render(tree(PROFILE));
    refuse();
    expect(screen.getByTestId("two-factor-setup-required")).toBeTruthy();

    auth.value = {
      ...auth.value,
      // The merged user still carries the old policy fields.
      user: { ...userWith({ graceEndsInDays: -1 }), has_2fa_enabled: true },
    };
    view.rerender(tree(PROFILE));

    expect(screen.queryByTestId("two-factor-setup-required")).toBeNull();
    expect(queryClient.invalidateQueries).toHaveBeenCalled();
  });

  it("does not cover the app inside the grace period when one action is refused", () => {
    auth.value.user = userWith({ graceEndsInDays: 5 });
    render(tree("/dashboard/develop"));
    refuse();

    expect(overlay()).not.toBeInTheDocument();
    expect(screen.getByText(/before your access is restricted/)).toBeTruthy();
  });

  it("reads the policy when it was turned on after the page loaded", () => {
    auth.value.user = { id: "user-1", has_2fa_enabled: false };
    render(tree("/dashboard/develop"));
    refuse();

    expect(auth.value.refreshUser).toHaveBeenCalledTimes(1);
    expect(overlay()).toBeInTheDocument();
  });

  // refreshUser as the auth provider does it: the answer is merged over the
  // user in context, so a field the server leaves out keeps its old value.
  const serverNowSays = (fresh) =>
    auth.value.refreshUser.mockImplementation(async () => {
      auth.value = {
        ...auth.value,
        user: { ...auth.value.user, ...fresh },
      };
      return fresh;
    });
  const refuseAndSettle = () => act(async () => refuse());

  it("asks for a new factor when the old one was removed elsewhere", async () => {
    // Set up in this tab, so the merged user still carries the policy fields.
    auth.value.user = {
      ...userWith({ graceEndsInDays: -1 }),
      has_2fa_enabled: true,
    };
    serverNowSays(userWith({ graceEndsInDays: -1 }));
    const view = render(tree("/dashboard/develop"));
    await refuseAndSettle();
    await refuseAndSettle();
    await refuseAndSettle();
    view.rerender(tree("/dashboard/develop"));

    // Nothing sent again to be refused again, and one read for the whole burst.
    expect(queryClient.invalidateQueries).not.toHaveBeenCalled();
    expect(auth.value.refreshUser).toHaveBeenCalledTimes(1);
    expect(overlay()).toBeInTheDocument();
  });

  it("sends nothing again while the user cannot be read", async () => {
    auth.value.user = {
      ...userWith({ graceEndsInDays: -1 }),
      has_2fa_enabled: true,
    };
    auth.value.refreshUser.mockRejectedValue({ statusCode: 503 });
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      render(tree("/dashboard/develop"));
      await refuseAndSettle();
      await refuseAndSettle();
      expect(queryClient.invalidateQueries).not.toHaveBeenCalled();
      expect(auth.value.refreshUser).toHaveBeenCalledTimes(1);

      // A later refusal tries the read again.
      vi.setSystemTime(Date.now() + 31 * 1000);
      await refuseAndSettle();
      expect(auth.value.refreshUser).toHaveBeenCalledTimes(2);
      expect(queryClient.invalidateQueries).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("covers the app when the grace period was shortened after the page loaded", async () => {
    auth.value.user = userWith({ graceEndsInDays: 5 });
    serverNowSays(userWith({ graceEndsInDays: -1 }));
    const view = render(tree("/dashboard/develop"));
    expect(screen.getByText(/before your access is restricted/)).toBeTruthy();
    await refuseAndSettle();
    view.rerender(tree("/dashboard/develop"));

    expect(overlay()).toBeInTheDocument();
    expect(screen.queryByText(/before your access is restricted/)).toBeNull();
  });

  it.each([
    [
      "a factor was set up on another device",
      { id: "user-1", has_2fa_enabled: true },
    ],
    ["the policy was turned off", { id: "user-1", has_2fa_enabled: false }],
  ])("lets go on the way to the setup when %s", async (_name, fresh) => {
    render(tree("/dashboard/develop"));
    refuse();
    expect(overlay()).toBeInTheDocument();

    serverNowSays(fresh);
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Set up 2FA" })),
    );

    expect(screen.getByTestId("where")).toHaveTextContent(PROFILE);
    expect(screen.queryByTestId("two-factor-setup-required")).toBeNull();
    // What was refused before is read again.
    expect(queryClient.invalidateQueries).toHaveBeenCalled();
  });
});
