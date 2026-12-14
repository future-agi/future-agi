import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const enqueueSnackbarMock = vi.fn();
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => enqueueSnackbarMock(...args),
}));

vi.mock("@simplewebauthn/browser", () => ({
  startRegistration: vi.fn(async () => ({ id: "cred-1", response: {} })),
}));

const axiosPostMock = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => axiosPostMock(...args) },
  endpoints: {
    passkey: {
      registerOptions: "/accounts/passkey/register/options/",
      registerVerify: "/accounts/passkey/register/verify/",
    },
  },
}));

import PasskeyRegisterDialog from "../PasskeyRegisterDialog";

describe("OME-1984: PasskeyRegisterDialog error display", () => {
  beforeEach(() => {
    enqueueSnackbarMock.mockReset();
    axiosPostMock.mockReset();
  });

  it("shows the server origin-mismatch message from response.data.result", async () => {
    const serverMsg =
      "Passkey registration failed because the browser origin does not match the configured app URL (http://localhost:3000). Update FRONTEND_URL or WEBAUTHN_ALLOWED_ORIGINS if accessing behind a proxy.";
    axiosPostMock.mockImplementation(async (url) => {
      if (url.includes("options")) {
        return {
          data: { challenge: "abc", rp: { id: "localhost", name: "FutureAGI" } },
        };
      }
      const err = new Error("Request failed");
      err.response = { data: { result: serverMsg } };
      throw err;
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <PasskeyRegisterDialog open onClose={vi.fn()} onSuccess={vi.fn()} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /^Continue$/i }));

    const saveBtn = await screen.findByRole("button", { name: /^Save$/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(serverMsg, {
        variant: "error",
      });
    });
  });
});
