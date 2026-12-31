import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ChangePasswordSection from "../ChangePasswordSection";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  setSession: vi.fn(),
  adoptRefreshCookie: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    auth: { changePassword: "/accounts/change-password/" },
  },
}));

vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: mocks.setSession,
  adoptRefreshCookie: mocks.adoptRefreshCookie,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));

function renderSection() {
  const qc = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ChangePasswordSection />
    </QueryClientProvider>,
  );
}

describe("ChangePasswordSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("calls POST /accounts/change-password/, adopts the refresh cookie, and resets inputs on success", async () => {
    mocks.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          message: "Password changed successfully.",
          access: "new-access-token",
        },
      },
    });

    renderSection();

    const currentInput = screen.getByLabelText("Current Password");
    const newInput = screen.getByLabelText("New Password");
    const confirmInput = screen.getByLabelText("Confirm New Password");

    fireEvent.change(currentInput, { target: { value: "OldPass!123" } });
    fireEvent.change(newInput, { target: { value: "NewPass!4567" } });
    fireEvent.change(confirmInput, { target: { value: "NewPass!4567" } });
    fireEvent.click(screen.getByRole("button", { name: "Update Password" }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith("/accounts/change-password/", {
        current_password: "OldPass!123",
        new_password: "NewPass!4567",
        // The server knows this name only and refuses any other field.
        repeat_password: "NewPass!4567",
      });
    });

    expect(mocks.setSession).toHaveBeenCalledWith("new-access-token", null);
    expect(mocks.adoptRefreshCookie).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Password changed successfully.",
      { variant: "success" },
    );
    expect(currentInput.value).toBe("");
    expect(newInput.value).toBe("");
    expect(confirmInput.value).toBe("");
  });

  it("does not adopt the refresh cookie when a response still returns refresh in its body", async () => {
    mocks.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          message: "Password changed successfully.",
          access: "new-access-token",
          refresh: "body-refresh-token",
        },
      },
    });

    renderSection();

    fireEvent.change(screen.getByLabelText("Current Password"), {
      target: { value: "OldPass!123" },
    });
    fireEvent.change(screen.getByLabelText("New Password"), {
      target: { value: "NewPass!4567" },
    });
    fireEvent.change(screen.getByLabelText("Confirm New Password"), {
      target: { value: "NewPass!4567" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Update Password" }));

    await waitFor(() => {
      expect(mocks.setSession).toHaveBeenCalledWith("new-access-token", null);
    });
    expect(mocks.adoptRefreshCookie).not.toHaveBeenCalled();
  });

  it("surfaces real API errors without faking success", async () => {
    mocks.post.mockRejectedValueOnce({
      response: {
        data: { status: false, result: "Current password is incorrect." },
      },
    });

    renderSection();

    fireEvent.change(screen.getByLabelText("Current Password"), {
      target: { value: "WrongPass!123" },
    });
    fireEvent.change(screen.getByLabelText("New Password"), {
      target: { value: "NewPass!4567" },
    });
    fireEvent.change(screen.getByLabelText("Confirm New Password"), {
      target: { value: "NewPass!4567" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Update Password" }));

    expect(
      await screen.findByText("Current password is incorrect."),
    ).toBeInTheDocument();
    expect(mocks.setSession).not.toHaveBeenCalled();
    expect(mocks.adoptRefreshCookie).not.toHaveBeenCalled();
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Current password is incorrect.",
      { variant: "error" },
    );
  });

  it("validates mismatched new passwords before sending request", () => {
    renderSection();

    fireEvent.change(screen.getByLabelText("Current Password"), {
      target: { value: "OldPass!123" },
    });
    fireEvent.change(screen.getByLabelText("New Password"), {
      target: { value: "NewPass!4567" },
    });
    fireEvent.change(screen.getByLabelText("Confirm New Password"), {
      target: { value: "Mismatch!999" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Update Password" }));

    expect(screen.getByText("New passwords do not match.")).toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();
  });
});
