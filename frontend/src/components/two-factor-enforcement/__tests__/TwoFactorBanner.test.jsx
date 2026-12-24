import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import TwoFactorBanner from "../TwoFactorBanner";

const mockNavigate = vi.fn();
const mockLogout = vi.fn();
let mockUser = null;

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: mockUser,
    logout: mockLogout,
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

function renderBanner(initialPath = "/dashboard/develop") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <TwoFactorBanner />
    </MemoryRouter>,
  );
}

describe("TwoFactorBanner", () => {
  beforeEach(() => {
    mockNavigate.mockReset();
    mockLogout.mockReset();
    sessionStorage.clear();
  });

  it("blocks access with overlay when org requires 2FA and grace period expired", () => {
    mockUser = {
      org_2fa_required: true,
      has_2fa_enabled: false,
      org_2fa_grace_ends_at: new Date(Date.now() - 86400000).toISOString(),
    };
    renderBanner("/dashboard/develop");
    expect(
      screen.getByText("Two-factor authentication required"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Set up 2FA" }));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/settings/profile-settings",
    );
  });

  it("blocks access immediately when org requires 2FA with no grace period", () => {
    mockUser = {
      org_2fa_required: true,
      has_2fa_enabled: false,
      org_2fa_grace_ends_at: null,
    };
    renderBanner("/dashboard/develop");
    expect(
      screen.getByText("Two-factor authentication required"),
    ).toBeInTheDocument();
  });

  it("shows non-blocking banner instead of overlay on the 2FA setup route", () => {
    mockUser = {
      org_2fa_required: true,
      has_2fa_enabled: false,
      org_2fa_grace_ends_at: new Date(Date.now() - 86400000).toISOString(),
    };
    renderBanner("/dashboard/settings/profile-settings");
    expect(
      screen.queryByText("Two-factor authentication required"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/Set up an authenticator app or passkey below/i),
    ).toBeInTheDocument();
  });

  it("renders nothing once the user has 2FA enabled", () => {
    mockUser = {
      org_2fa_required: true,
      has_2fa_enabled: true,
      org_2fa_grace_ends_at: new Date(Date.now() - 86400000).toISOString(),
    };
    const { container } = renderBanner("/dashboard/develop");
    expect(container.firstChild).toBeNull();
  });
});
