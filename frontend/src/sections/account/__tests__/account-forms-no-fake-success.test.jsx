import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const enqueueSnackbarMock = vi.fn();
const axiosPostMock = vi.fn();

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: enqueueSnackbarMock }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      displayName: "Ada Lovelace",
      email: "ada@example.com",
      photoURL: "https://example.com/avatar.png",
      phoneNumber: "+1-555-0100",
      country: "United Kingdom",
      address: "1 Main Street",
      state: "London",
      city: "London",
      zipCode: "SW1A 1AA",
      about: "Mathematician",
      isPublic: false,
    },
  }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => axiosPostMock(...args),
  },
  endpoints: {
    stripe: {
      updateUserFullName: "/accounts/update-user-full-name/",
    },
  },
}));

vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), debug: vi.fn(), info: vi.fn() },
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="icon" />,
}));

vi.mock("src/components/image", () => ({
  default: ({ alt, src }) => <img alt={alt || ""} src={src || ""} />,
}));

import AccountGeneral from "../account-general";
import AccountNotifications from "../account-notifications";
import AccountSocialLinks from "../account-social-links";
import UserQuickEditForm from "src/sections/user/user-quick-edit-form";

describe("Account & user quick-edit forms never fake Update success!", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("AccountGeneral displays only persisted profile fields and submits edited displayName to updateUserFullName", async () => {
    axiosPostMock.mockResolvedValueOnce({ status: 200 });
    render(<AccountGeneral />);

    // Unpersisted template fields are hidden so every editable control is saved
    expect(screen.queryByLabelText(/phone number/i)).toBeNull();
    expect(screen.queryByLabelText(/^address$/i)).toBeNull();
    expect(screen.queryByLabelText(/zip\/code/i)).toBeNull();
    expect(screen.queryByLabelText(/about/i)).toBeNull();
    expect(screen.queryByRole("button", { name: /delete user/i })).toBeNull();

    const emailInput = screen.getByLabelText(/email address/i);
    expect(emailInput.disabled).toBe(true);

    const nameInput = screen.getByLabelText(/^name$/i);
    fireEvent.change(nameInput, { target: { value: "Grace Hopper" } });

    const submit = screen.getByRole("button", { name: /save changes/i });
    fireEvent.click(submit);

    await waitFor(() => {
      expect(axiosPostMock).toHaveBeenCalledWith(
        "/accounts/update-user-full-name/",
        { name: "Grace Hopper" },
      );
    });
    expect(enqueueSnackbarMock).toHaveBeenCalledWith("Profile updated.", {
      variant: "success",
    });
  });

  it("AccountNotifications does not fake Update success! when no onSave handler is wired", async () => {
    render(<AccountNotifications />);

    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        expect.stringMatching(/not supported/i),
        { variant: "warning" },
      );
    });
    expect(enqueueSnackbarMock).not.toHaveBeenCalledWith("Update success!");
  });

  it("AccountSocialLinks does not fake Update success! when no onSave handler is wired", async () => {
    render(
      <AccountSocialLinks
        socialLinks={{
          facebook: "",
          instagram: "",
          linkedin: "",
          twitter: "",
        }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        expect.stringMatching(/not supported/i),
        { variant: "warning" },
      );
    });
    expect(enqueueSnackbarMock).not.toHaveBeenCalledWith("Update success!");
  });

  it("UserQuickEditForm does not fake Update success! when no onSave handler is wired", async () => {
    const onClose = vi.fn();
    render(
      <UserQuickEditForm
        open
        onClose={onClose}
        currentUser={{
          name: "Ada",
          email: "ada@example.com",
          phone_number: "555-0100",
          address: "1 Main St",
          country: "United Kingdom",
          state: "London",
          city: "London",
          zip_code: "SW1A",
          company: "Analytical Engines",
          role: "Admin",
          status: "",
        }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /update/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        expect.stringMatching(/not supported/i),
        { variant: "warning" },
      );
    });
    expect(enqueueSnackbarMock).not.toHaveBeenCalledWith("Update success!");
    expect(onClose).not.toHaveBeenCalled();
  });
});
