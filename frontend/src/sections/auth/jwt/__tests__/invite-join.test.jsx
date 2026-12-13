import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  renderWithRouter,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import InviteJoinPage from "../invite-join";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  logout: vi.fn(),
  switchOrganization: vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { email: "signed-in@example.com" },
    logout: mocks.logout,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ switchOrganization: mocks.switchOrganization }),
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ inviteId: "invite-1", token: "token-1" }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    rbac: { inviteJoin: (inviteId, token) => `/join/${inviteId}/${token}` },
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
vi.mock("src/components/iconify", () => ({ default: () => null }));

const OFFER = {
  data: {
    result: {
      organization_name: "Acme",
      org_level: 3,
      org_role: "Member",
      invited_by: "Ada",
    },
  },
};
const REFUSED = {
  statusCode: 400,
  result: "This invitation link is invalid or has expired.",
};

const assign = vi.fn();
beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("location", { ...window.location, assign });
});
afterEach(() => {
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

function renderPage() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <InviteJoinPage />
    </QueryClientProvider>,
  );
}

describe("following an invite link", () => {
  it("shows what the invite offers without joining", async () => {
    mocks.get.mockResolvedValue(OFFER);

    renderPage();

    expect(
      await screen.findByRole("heading", { name: "Join Acme" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Ada invited you")).toBeInTheDocument();
    expect(screen.getByText(/You’ll join as Member/)).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledWith("/join/invite-1/token-1");
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("joins only when asked, then opens the organization", async () => {
    mocks.get.mockResolvedValue(OFFER);
    mocks.post.mockResolvedValue({
      data: { result: { organization_id: "org-9", organization_name: "Acme" } },
    });
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Join Acme" }));

    await waitFor(() =>
      expect(mocks.switchOrganization).toHaveBeenCalledWith("org-9"),
    );
    expect(mocks.post).toHaveBeenCalledWith("/join/invite-1/token-1");
  });

  it.each([
    ["a limit", { statusCode: 429 }],
    ["a server error", { statusCode: 503 }],
    ["no answer", new Error("Network Error")],
  ])("offers a retry after %s, then shows the invite", async (_, failure) => {
    mocks.get.mockRejectedValueOnce(failure).mockResolvedValue(OFFER);
    const user = userEvent.setup();

    renderPage();
    expect(
      await screen.findByRole("heading", {
        name: /We couldn.t load this invitation/,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/This invitation can.t be used/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(
      await screen.findByRole("heading", { name: "Join Acme" }),
    ).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("says a refused link cannot be used, without naming the invited address", async () => {
    mocks.get.mockRejectedValue(REFUSED);

    renderPage();

    expect(
      await screen.findByRole("heading", {
        name: /This invitation can.t be used/,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Signed in as signed-in@example.com"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Join/ })).toBeNull();
  });

  it("signs out and comes back to the link to use another account", async () => {
    const link = "/invite/join/invite-1/token-1";
    // The page reads its path from the router, so open it at the link.
    vi.unstubAllGlobals();
    window.history.replaceState({}, "", link);
    vi.stubGlobal("location", { ...window.location, assign });
    mocks.get.mockRejectedValue(REFUSED);
    mocks.logout.mockResolvedValue(undefined);
    const user = userEvent.setup();

    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <InviteJoinPage />
      </QueryClientProvider>,
      { route: link },
    );
    await user.click(
      await screen.findByRole("button", {
        name: "Sign in with another account",
      }),
    );

    await waitFor(() => expect(mocks.logout).toHaveBeenCalled());
    expect(assign).toHaveBeenCalledExactlyOnceWith(
      `/auth/jwt/login?returnTo=${encodeURIComponent(link)}`,
    );
  });

  it("asks to wait when joins are being limited", async () => {
    mocks.get.mockResolvedValue(OFFER);
    mocks.post.mockRejectedValue({ statusCode: 429 });
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Join Acme" }));

    expect(await screen.findByText(/Too many attempts/)).toBeInTheDocument();
    expect(mocks.switchOrganization).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Join Acme" })).toBeEnabled();
  });

  it("turns a refused join into the cannot-be-used page", async () => {
    mocks.get.mockResolvedValue(OFFER);
    mocks.post.mockRejectedValue(REFUSED);
    const user = userEvent.setup();

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Join Acme" }));

    expect(
      await screen.findByRole("heading", {
        name: /This invitation can.t be used/,
      }),
    ).toBeInTheDocument();
    expect(mocks.switchOrganization).not.toHaveBeenCalled();
  });
});
