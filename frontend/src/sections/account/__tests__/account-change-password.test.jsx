import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";
import { AuthContext } from "src/auth/context/jwt/auth-context";

const mockPost = vi.fn();
const mockEnqueueSnackbar = vi.fn();
const mockSetSession = vi.fn();
const mockAdoptRefreshCookie = vi.fn();
const mockLoggerError = vi.fn();
const mockLoggerDebug = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    auth: {
      changePassword: "/accounts/change-password/",
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({
    enqueueSnackbar: mockEnqueueSnackbar,
  }),
}));

vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: (...args) => mockSetSession(...args),
  adoptRefreshCookie: (...args) => mockAdoptRefreshCookie(...args),
}));

vi.mock("src/utils/logger", () => ({
  default: {
    error: (...args) => mockLoggerError(...args),
    debug: (...args) => mockLoggerDebug(...args),
  },
}));

import AccountChangePassword from "../account-change-password";

describe("AccountChangePassword", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockEnqueueSnackbar.mockReset();
    mockSetSession.mockReset();
    mockAdoptRefreshCookie.mockReset();
    mockLoggerError.mockReset();
    mockLoggerDebug.mockReset();
  });

  it("calls the change-password API, rotates access session, adopts refresh cookie, and never logs passwords", async () => {
    const onSuccess = vi.fn();
    mockPost.mockResolvedValue({
      status: 200,
      data: {
        status: true,
        result: {
          message: "Password changed successfully.",
          access: "fresh-access-token",
        },
      },
    });

    render(<AccountChangePassword embedded onSuccess={onSuccess} />);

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
      expect(mockPost).toHaveBeenCalledWith("/accounts/change-password/", {
        current_password: "CurrentPass1!",
        new_password: "UpdatedPass9!",
        repeat_password: "UpdatedPass9!",
      });
    });

    expect(mockSetSession).toHaveBeenCalledWith("fresh-access-token");
    expect(mockAdoptRefreshCookie).toHaveBeenCalledTimes(1);
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "Password changed successfully.",
      { variant: "success" },
    );
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(mockLoggerDebug).not.toHaveBeenCalled();
  });

  it("does not adopt the refresh cookie when a response returns refresh in its body", async () => {
    mockPost.mockResolvedValue({
      status: 200,
      data: {
        status: true,
        result: {
          message: "Password changed successfully.",
          access: "fresh-access-token",
          refresh: "legacy-refresh-token",
        },
      },
    });

    render(<AccountChangePassword />);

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
      expect(mockSetSession).toHaveBeenCalledWith("fresh-access-token");
    });
    expect(mockAdoptRefreshCookie).not.toHaveBeenCalled();
  });

  it("surfaces real API errors instead of faking success", async () => {
    const onSuccess = vi.fn();
    mockPost.mockRejectedValue({
      response: {
        status: 400,
        data: { message: "Current password is incorrect." },
      },
    });

    render(<AccountChangePassword onSuccess={onSuccess} />);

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
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Current password is incorrect.",
        { variant: "error" },
      );
    });

    expect(mockSetSession).not.toHaveBeenCalled();
    expect(mockAdoptRefreshCookie).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it("blocks submission when new password matches current password", async () => {
    render(<AccountChangePassword />);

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
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("disables password changes for SSO users", () => {
    render(
      <AuthContext.Provider value={{ user: { signs_in_with_sso: true } }}>
        <AccountChangePassword />
      </AuthContext.Provider>,
    );

    expect(
      screen.getByRole("button", { name: /change password/i }),
    ).toBeDisabled();
    expect(screen.getByText(/single sign-on/i)).toBeInTheDocument();
  });
});
