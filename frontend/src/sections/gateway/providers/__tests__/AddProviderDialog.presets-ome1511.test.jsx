import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import AddProviderDialog from "../AddProviderDialog";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("../hooks/useGatewayConfig", () => ({
  useUpdateProvider: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useFetchProviderModels: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../models/hooks/useManagedModels", () => ({
  useManagedCatalog: () => ({ data: null }),
}));

function renderDialog(props = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ThemeProvider theme={createTheme()}>
        <AddProviderDialog
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("AddProviderDialog OME-1511 presets and unknown-card safety", () => {
  it("opens the DeepSeek preset instead of substituting OpenAI when clicked from quick-connect", () => {
    renderDialog({ initialPreset: "deepseek" });
    expect(screen.queryByTestId("unknown-preset-alert")).toBeNull();
    expect(screen.getByDisplayValue("https://api.deepseek.com")).toBeInTheDocument();
  });

  it("opens Perplexity Sonar with empty apiPathPrefix and https://api.perplexity.ai", () => {
    renderDialog({ initialPreset: "perplexity" });
    expect(screen.queryByTestId("unknown-preset-alert")).toBeNull();
    expect(screen.getByDisplayValue("https://api.perplexity.ai")).toBeInTheDocument();
  });

  it("opens Deepgram with its native deepgram endpoint", () => {
    renderDialog({ initialPreset: "deepgram" });
    expect(screen.queryByTestId("unknown-preset-alert")).toBeNull();
    expect(screen.getByDisplayValue("https://api.deepgram.com")).toBeInTheDocument();
  });

  it("refuses an unknown initialPreset instead of silently substituting OpenAI", () => {
    renderDialog({ initialPreset: "nonexistent-vendor" });
    expect(screen.getByTestId("unknown-preset-alert")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("https://api.openai.com/v1")).toBeNull();
    expect(screen.getByRole("button", { name: "Add provider" })).toBeDisabled();
  });
});
