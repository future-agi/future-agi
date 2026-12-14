import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  setSession: vi.fn(),
  setRefreshToken: vi.fn(),
  loggerError: vi.fn(),
  loggerDebug: vi.fn(),
  user: { email: "alice@example.com", signs_in_with_sso: false },
}));

vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => mocks.post(...args) },
  endpoints: {
    auth: {
      changePassword: "/accounts/change-password/",
      passwordResetInitiate: "/accounts/password-reset-initiate/",
    },
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: mocks.user }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: (...args) => mocks.setSession(...args),
  setRefreshToken: (...args) => mocks.setRefreshToken(...args),
}));

vi.mock("src/utils/logger", () => ({
  default: {
    error: (...args) => mocks.loggerError(...args),
    debug: (...args) => mocks.loggerDebug(...args),
  },
}));

import AccountChangePassword from "../account-change-password";

const renderWithQuery = (ui = <AccountChangePassword />) => {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
};

beforeEach(() => {
  mocks.post.mockReset();
  mocks.enqueueSnackbar.mockReset();
  mocks.setSession.mockReset();
  mocks.setRefreshToken.mockReset();
  mocks.loggerError.mockReset();
  mocks.loggerDebug.mockReset();
  mocks.user = { email: "alice@example.com", signs_in_with_sso: false };
});

describe("AccountChangePassword", () => {
  it("calls the change-password API, rotates tokens, and never logs passwords", async () => {
    const onSuccess = vi.fn();
    mocks.post.mockResolvedValue({
      status: 200,
      data: {
        status: true,
        result: {
          message: "Password changed successfully.",
          access: "fresh-access-token",
          refresh: "fresh-refresh-token",
        },
      },
    });

    renderWithQuery(<AccountChangePassword onSuccess={onSuccess} />);

    fireEvent.change(screen.getByPlaceholderText("Enter current password"), {
      target: { value: "CurrentPass1!" },
    });
    fireEvent.change(screen.getByPlaceholderText("New password"), {
      target: { value: "UpdatedPass9!" },
    });
    fireEvent.change(screen.getByPlaceholderText("Confirm new password"), {
      target: { value: "UpdatedPass9!" },
    });

    fireEvent.click(screen.getByRole("button", { name: /change password/i }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith("/accounts/change-password/", {
        current_password: "CurrentPass1!",
        new_password: "UpdatedPass9!",
        repeat_password: "UpdatedPass9!",
      });
    });

    expect(mocks.setSession).toHaveBeenCalledWith("fresh-access-token");
    expect(mocks.setRefreshToken).toHaveBeenCalledWith("fresh-refresh-token");
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Password changed successfully.",
      { variant: "success" },
    );
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(mocks.loggerDebug).not.toHaveBeenCalled();
  });

  it("surfaces real API errors instead of faking success", async () => {
    const onSuccess = vi.fn();
    mocks.post.mockRejectedValue({
      response: {
        status: 400,
        data: { message: "Current password is incorrect." },
      },
    });

    renderWithQuery(<AccountChangePassword onSuccess={onSuccess} />);

    fireEvent.change(screen.getByPlaceholderText("Enter current password"), {
      target: { value: "WrongPass1!" },
    });
    fireEvent.change(screen.getByPlaceholderText("New password"), {
      target: { value: "UpdatedPass9!" },
    });
    fireEvent.change(screen.getByPlaceholderText("Confirm new password"), {
      target: { value: "UpdatedPass9!" },
    });

    fireEvent.click(screen.getByRole("button", { name: /change password/i }));

    await waitFor(() => {
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "Current password is incorrect.",
        { variant: "error" },
      );
    });

    expect(mocks.setSession).not.toHaveBeenCalled();
    expect(mocks.setRefreshToken).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it("blocks submission when new password matches current password", async () => {
    renderWithQuery();

    fireEvent.change(screen.getByPlaceholderText("Enter current password"), {
      target: { value: "SamePass1!" },
    });
    fireEvent.change(screen.getByPlaceholderText("New password"), {
      target: { value: "SamePass1!" },
    });
    fireEvent.change(screen.getByPlaceholderText("Confirm new password"), {
      target: { value: "SamePass1!" },
    });

    fireEvent.click(screen.getByRole("button", { name: /change password/i }));

    expect(
      await screen.findByText(
        "New password must be different than current password",
      ),
    ).toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("sends a real password reset request for the signed-in user email", async () => {
    mocks.post.mockResolvedValueOnce({ status: 200, data: { status: true } });
    renderWithQuery();

    const button = screen.getByRole("button", {
      name: /send password reset link/i,
    });
    expect(button).toBeEnabled();
    fireEvent.click(button);

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/password-reset-initiate/",
        { email: "alice@example.com" },
      ),
    );
    expect(
      await screen.findByText(
        /a link to change your password has been sent to alice@example\.com/i,
      ),
    ).toBeInTheDocument();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "A link to change your password has been sent to your email",
      { variant: "success" },
    );
  });

  it("shows an error alert when the reset request fails", async () => {
    mocks.post.mockRejectedValueOnce(new Error("network error"));
    renderWithQuery();

    fireEvent.click(
      screen.getByRole("button", { name: /send password reset link/i }),
    );

    expect(
      await screen.findByText(
        /failed to send password reset link\. please try again\./i,
      ),
    ).toBeInTheDocument();
  });

  it("disables reset link button for SSO users", () => {
    mocks.user = { email: "sso@example.com", signs_in_with_sso: true };
    renderWithQuery();

    expect(
      screen.getByRole("button", { name: /send password reset link/i }),
    ).toBeDisabled();
    expect(screen.getByText(/single sign-on/i)).toBeInTheDocument();
  });
});
