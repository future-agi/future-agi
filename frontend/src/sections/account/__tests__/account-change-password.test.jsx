import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  user: { email: "alice@example.com", signs_in_with_sso: false },
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    auth: {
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

import AccountChangePassword from "../account-change-password";

const renderWithQuery = () => {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AccountChangePassword />
    </QueryClientProvider>,
  );
};

describe("AccountChangePassword", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.enqueueSnackbar.mockReset();
    mocks.user = { email: "alice@example.com", signs_in_with_sso: false };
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
