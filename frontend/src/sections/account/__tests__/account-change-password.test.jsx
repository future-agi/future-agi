import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

const mockPost = vi.fn();
const mockEnqueueSnackbar = vi.fn();
const mockSetSession = vi.fn();
const mockSetRefreshToken = vi.fn();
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
  setRefreshToken: (...args) => mockSetRefreshToken(...args),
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
    mockSetRefreshToken.mockReset();
    mockLoggerError.mockReset();
    mockLoggerDebug.mockReset();
  });

  it("calls the change-password API, rotates tokens, and never logs passwords", async () => {
    const onSuccess = vi.fn();
    mockPost.mockResolvedValue({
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

    render(<AccountChangePassword onSuccess={onSuccess} />);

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
    expect(mockSetRefreshToken).toHaveBeenCalledWith("fresh-refresh-token");
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "Password changed successfully.",
      { variant: "success" },
    );
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(mockLoggerDebug).not.toHaveBeenCalled();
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
    expect(mockSetRefreshToken).not.toHaveBeenCalled();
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
});
