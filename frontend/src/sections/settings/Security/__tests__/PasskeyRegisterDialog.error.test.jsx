import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  startRegistration: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));
vi.mock("@simplewebauthn/browser", () => ({
  startRegistration: mocks.startRegistration,
}));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    passkey: {
      registerOptions: "/accounts/passkey/register/options/",
      registerVerify: "/accounts/passkey/register/verify/",
    },
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import PasskeyRegisterDialog from "../PasskeyRegisterDialog";

describe("PasskeyRegisterDialog server error display", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("surfaces Django result error naming configured app URL", async () => {
    mocks.post
      .mockResolvedValueOnce({ data: { challenge: "abc" } })
      .mockRejectedValueOnce({
        response: {
          data: {
            status: false,
            result:
              "Passkey registration failed because the browser origin does not match the configured app URL (https://app.example.com).",
          },
        },
      });
    mocks.startRegistration.mockResolvedValueOnce({ id: "cred-1" });

    const client = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <PasskeyRegisterDialog open onClose={vi.fn()} onSuccess={vi.fn()} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /continue/i }));
    const saveBtn = await screen.findByRole("button", { name: /save/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringContaining("https://app.example.com"),
        { variant: "error" },
      );
    });
  });
});
