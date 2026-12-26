import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

const mockUpdateMutate = vi.fn();
const mockUpdateReset = vi.fn();
const mockSavedModels = { current: [] };
const mockFetchModelsMutate = vi.fn((args, opts) => {
  if (args?.savedModelsOnly) {
    opts?.onSuccess?.({ models: mockSavedModels.current });
  }
});
const mockUpdateState = {
  mutate: mockUpdateMutate,
  reset: mockUpdateReset,
  isPending: false,
  isError: false,
  error: null,
};

vi.mock("../hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => mockUpdateState,
  useFetchProviderModels: () => ({
    mutate: mockFetchModelsMutate,
    isPending: false,
  }),
}));

vi.mock("../../models/hooks/useManagedModels", () => ({
  useManagedCatalog: () => ({ data: null }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

import AddProviderDialog from "../AddProviderDialog";

const theme = createTheme();

function renderDialog(props) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ThemeProvider theme={theme}>
        <AddProviderDialog open gatewayId="gw-1" onClose={vi.fn()} {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("AddProviderDialog safeguards", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUpdateState.isError = false;
    mockUpdateState.error = null;
    mockSavedModels.current = [];
  });

  it("opens on the first unconnected provider when no initialPreset is forced", () => {
    renderDialog({
      existingNames: ["openai"],
      existingProviders: {
        openai: {
          base_url: "https://api.openai.com/v1",
          api_format: "openai",
          models: ["gpt-4o", "gpt-4o-mini"],
        },
      },
    });

    expect(screen.queryByText(/Already connected/i)).toBeNull();
  });

  it("keeps saved models hydrated when opening an already-connected preset", async () => {
    mockSavedModels.current = ["gpt-4o", "gpt-4o-mini"];
    renderDialog({
      initialPreset: "openai",
      existingNames: ["openai"],
      existingProviders: {
        openai: {
          base_url: "https://api.openai.com/v1",
          api_format: "openai",
          models: ["gpt-4o", "gpt-4o-mini"],
          key_hint: "sk-proj...1234",
        },
      },
    });

    await waitFor(() => {
      expect(screen.getByText("gpt-4o")).toBeTruthy();
      expect(screen.getByText("gpt-4o-mini")).toBeTruthy();
    });
  });

  it("blocks silently overwriting a turned-off provider with the same name", () => {
    renderDialog({
      initialPreset: "openai",
      existingNames: ["openai"],
      existingProviders: {
        openai: {
          enabled: false,
          base_url: "https://api.openai.com/v1",
          api_format: "openai",
          models: ["gpt-4o"],
        },
      },
    });

    expect(
      screen.getByTestId("disabled-provider-collision-alert"),
    ).toBeTruthy();
    const saveBtn = screen.getByRole("button", { name: /add provider|save/i });
    expect(saveBtn.disabled).toBe(true);
  });

  it("preserves an existing routing weight set via the API when editing a provider", async () => {
    mockSavedModels.current = ["gpt-4o"];
    renderDialog({
      provider: {
        name: "openai",
        config: {
          base_url: "https://api.openai.com/v1",
          api_format: "openai",
          models: ["gpt-4o"],
          weight: 2.5,
          key_hint: "sk-proj...1234",
        },
      },
      existingNames: ["openai"],
      existingProviders: {
        openai: {
          base_url: "https://api.openai.com/v1",
          api_format: "openai",
          models: ["gpt-4o"],
          weight: 2.5,
          key_hint: "sk-proj...1234",
        },
      },
    });

    await waitFor(() => {
      expect(screen.getByText("gpt-4o")).toBeTruthy();
    });

    const saveBtn = screen.getByRole("button", { name: /save changes/i });
    fireEvent.click(saveBtn);

    expect(mockUpdateMutate).toHaveBeenCalledTimes(1);
    const [payload] = mockUpdateMutate.mock.calls[0];
    expect(payload.config.weight).toBe(2.5);
  });

  it("clears a stale save error when the user edits an input", async () => {
    mockUpdateState.isError = true;
    mockUpdateState.error = new Error("Upstream rejected key");

    renderDialog({
      existingNames: [],
      existingProviders: {},
    });

    expect(screen.getByText("Upstream rejected key")).toBeTruthy();
    mockUpdateReset.mockClear();

    const keyInput = screen.getByLabelText(/api key/i);
    fireEvent.change(keyInput, { target: { value: "sk-new-key" } });

    await waitFor(() => {
      expect(mockUpdateReset).toHaveBeenCalled();
    });
  });
});
