import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { analyticsUrl, pageViewPath } from "src/utils/analytics-url";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  enqueueSnackbar: vi.fn(),
  logout: vi.fn(),
  auth: {
    authenticated: true,
    loading: false,
  },
  params: {
    token: "signed-invite-token-123",
  },
  location: {
    pathname: "/auth/jwt/invitation/accept-existing/signed-invite-token-123",
    state: null,
  },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    invite: {
      accept_existing_invitation: "/accounts/organization/invite/accept/",
    },
  },
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useLocation: () => mocks.location,
  };
});

vi.mock("src/routes/hooks", () => ({
  useParams: () => mocks.params,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    authenticated: mocks.auth.authenticated,
    loading: mocks.auth.loading,
    startupWait: mocks.auth.startupWait,
    logout: mocks.logout,
  }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

import InviteAcceptExistingPage from "../invite-accept-existing";

const renderPage = () => render(<InviteAcceptExistingPage />);

describe("InviteAcceptExistingPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.auth.authenticated = true;
    mocks.auth.loading = false;
    mocks.auth.startupWait = null;
    mocks.params.token = "signed-invite-token-123";
    mocks.location.pathname =
      "/auth/jwt/invitation/accept-existing/signed-invite-token-123";
    mocks.logout.mockResolvedValue(undefined);
  });

  it("says why it waits after too many requests, and goes on by itself", async () => {
    mocks.auth.authenticated = false;
    mocks.auth.loading = true;
    mocks.auth.startupWait = 60_000;
    mocks.get.mockResolvedValue({ data: { valid: true, org_name: "Acme" } });
    const { rerender } = renderPage();
    expect(screen.getByText("Too many requests")).toBeInTheDocument();
    expect(screen.getByText(/in about a minute/)).toBeInTheDocument();
    expect(mocks.navigate).not.toHaveBeenCalled();

    mocks.auth.authenticated = true;
    mocks.auth.loading = false;
    mocks.auth.startupWait = null;
    rerender(<InviteAcceptExistingPage />);
    expect((await screen.findAllByText(/Acme/)).length).toBeGreaterThan(0);
    expect(screen.queryByText("Too many requests")).toBeNull();
  });

  it("shows loading state while auth context is initializing", () => {
    mocks.auth.loading = true;
    mocks.auth.authenticated = false;

    renderPage();

    expect(screen.getByText("Loading invitation")).toBeInTheDocument();
    expect(screen.getByText("Checking your session…")).toBeInTheDocument();
    expect(mocks.get).not.toHaveBeenCalled();
    expect(mocks.navigate).not.toHaveBeenCalled();
  });

  it("redirects unauthenticated users to login with returnTo", async () => {
    mocks.auth.authenticated = false;

    renderPage();

    await waitFor(() => {
      expect(mocks.navigate).toHaveBeenCalledWith(
        `${paths.auth.jwt.login}?returnTo=${encodeURIComponent(
          mocks.location.pathname,
        )}`,
        { replace: true },
      );
    });
    expect(mocks.get).not.toHaveBeenCalled();
  });

  it("renders invite preview and accepts invitation via POST", async () => {
    mocks.get.mockResolvedValue({
      data: {
        valid: true,
        invite_id: "inv-1",
        organization_id: "org-1",
        org_name: "Acme Labs",
        email: "alice@example.com",
        invited_by: "Bob Owner",
      },
    });
    mocks.post.mockResolvedValue({
      data: {
        accepted: true,
        invite_id: "inv-1",
        organization_id: "org-1",
        org_name: "Acme Labs",
      },
    });

    renderPage();

    expect(await screen.findByText("Join Acme Labs")).toBeInTheDocument();
    expect(screen.getByText("Bob Owner invited you")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Accept this invitation to join Acme Labs as alice@example.com.",
      ),
    ).toBeInTheDocument();

    expect(mocks.get).toHaveBeenCalledWith(
      "/accounts/organization/invite/accept/",
      expect.objectContaining({
        params: { token: "signed-invite-token-123" },
        signal: expect.any(AbortSignal),
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Accept invitation" }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/organization/invite/accept/",
        { token: "signed-invite-token-123" },
      );
    });

    expect(await screen.findByText("You joined Acme Labs")).toBeInTheDocument();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith("Joined Acme Labs", {
      variant: "success",
    });
    expect(
      screen.getByRole("button", { name: "Go to dashboard" }),
    ).toBeInTheDocument();
  });

  it("handles 403 authenticated_user_mismatch with logout and retry", async () => {
    mocks.get.mockRejectedValue({
      statusCode: 403,
      code: "authenticated_user_mismatch",
      error:
        "You are logged in as a different user. Please logout first to use this invitation link.",
    });

    renderPage();

    expect(await screen.findByText("Wrong account")).toBeInTheDocument();
    expect(
      screen.getByText(
        "You are logged in as a different user. Please logout first to use this invitation link.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Log out & try again" }),
    );

    await waitFor(() => {
      expect(mocks.logout).toHaveBeenCalledTimes(1);
      expect(mocks.navigate).toHaveBeenCalledWith(
        `${paths.auth.jwt.login}?returnTo=${encodeURIComponent(
          mocks.location.pathname,
        )}`,
        { replace: true },
      );
    });
  });

  it("handles 403 support-session refusal cleanly", async () => {
    mocks.get.mockRejectedValue({
      statusCode: 403,
      error: "Support sessions cannot accept organization invitations.",
    });

    renderPage();

    expect(await screen.findByText("Action not available")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Support sessions cannot accept organization invitations.",
      ),
    ).toBeInTheDocument();
  });

  it("handles expired, cancelled, replayed, tampered, or deactivated invite 400 errors", async () => {
    mocks.get.mockRejectedValue({
      statusCode: 400,
      error: "Invitation link is invalid or has expired.",
    });

    renderPage();

    expect(
      await screen.findByText("Invite link unavailable"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Invitation link is invalid or has expired."),
    ).toBeInTheDocument();
  });

  it("redirects to login on 401 from preview endpoint", async () => {
    mocks.get.mockRejectedValue({
      statusCode: 401,
      error: "Authentication credentials were not provided.",
    });

    renderPage();

    await waitFor(() => {
      expect(mocks.navigate).toHaveBeenCalledWith(
        `${paths.auth.jwt.login}?returnTo=${encodeURIComponent(
          mocks.location.pathname,
        )}`,
        { replace: true },
      );
    });
  });

  it("transitions to unavailable state when POST fails with 400", async () => {
    mocks.get.mockResolvedValue({
      data: {
        valid: true,
        invite_id: "inv-2",
        organization_id: "org-2",
        org_name: "Beta Corp",
        email: "alice@example.com",
        invited_by: "",
      },
    });
    mocks.post.mockRejectedValue({
      statusCode: 400,
      error: "Invitation link is invalid or has expired.",
    });

    renderPage();

    expect(await screen.findByText("Join Beta Corp")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Accept invitation" }));

    expect(
      await screen.findByText("Invite link unavailable"),
    ).toBeInTheDocument();
  });

  it("ignores rapid double-clicks on Accept so only one POST is sent", async () => {
    mocks.get.mockResolvedValue({
      data: {
        valid: true,
        invite_id: "inv-double",
        organization_id: "org-double",
        org_name: "Gamma Labs",
        email: "alice@example.com",
        invited_by: "Carol Owner",
      },
    });
    let resolvePost;
    mocks.post.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    renderPage();

    expect(await screen.findByText("Join Gamma Labs")).toBeInTheDocument();
    const acceptButton = screen.getByRole("button", {
      name: "Accept invitation",
    });

    fireEvent.click(acceptButton);
    fireEvent.click(acceptButton);

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledTimes(1);
    });

    resolvePost({
      data: {
        accepted: true,
        invite_id: "inv-double",
        organization_id: "org-double",
        org_name: "Gamma Labs",
      },
    });

    expect(
      await screen.findByText("You joined Gamma Labs"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Invite link unavailable"),
    ).not.toBeInTheDocument();
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it("normalizes accept-existing invite paths in analytics helpers", () => {
    const raw =
      "https://app.example.test/auth/jwt/invitation/accept-existing/signed-tok-xyz";
    expect(analyticsUrl(raw)).toBe(
      "https://app.example.test/auth/jwt/invitation/accept-existing/:token",
    );
    expect(
      pageViewPath("/auth/jwt/invitation/accept-existing/signed-tok-xyz"),
    ).toBe("/auth/jwt/invitation/accept-existing/:token");
  });
});
