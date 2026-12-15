import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: vi.fn(), delete: vi.fn() },
  endpoints: {
    develop: { apiKey: { status: "/api-keys/status/" } },
    settings: { customModal: { getCustomModal: "/custom-models/" } },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Common/ConfigureKeys/KeyCard", () => {
  function MockKeyCard({ data }) {
    return <div data-testid="provider-card">{data?.display_name}</div>;
  }
  MockKeyCard.propTypes = { data: PropTypes.object };
  return { default: MockKeyCard };
});
vi.mock("../CloudProviderCard", () => {
  function MockCloudProviderCard({ provider, data }) {
    const row = provider || data;
    return <div data-testid="provider-card">{row?.display_name}</div>;
  }
  MockCloudProviderCard.propTypes = {
    provider: PropTypes.object,
    data: PropTypes.object,
  };
  return { default: MockCloudProviderCard };
});
vi.mock("../CustomModalKeyCard", () => ({ default: () => null }));
vi.mock("src/pages/dashboard/settings/AddCustomModal", () => ({
  default: () => null,
}));

import {
  filterAndSortProviders,
  isVisibleProvider,
} from "../KeysHelper";
import { useApiKeysStatus } from "src/api/model/api-keys";
import KeysDrawer from "../KeysDrawer";
import ConfigureKeys from "src/sections/develop-detail/Common/ConfigureKeys/ConfigureKeys";
import AIProviders from "src/pages/dashboard/settings/AIProviders";

const RAW_PROVIDERS = [
  {
    provider: "openai",
    display_name: "OpenAI",
    type: "text",
    has_key: true,
    masked_key: "sk-****",
  },
  {
    provider: "palm",
    display_name: "PaLM",
    type: "text",
    has_key: false,
    masked_key: null,
  },
  {
    provider: "bedrock",
    display_name: "AWS Bedrock",
    type: "json",
    has_key: false,
    masked_key: null,
  },
];

const renderProvidersTree = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={createTheme({ palette: palette("light") })}>
          <MemoryRouter>{ui}</MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
};

describe("PaLM hidden from frontend provider pickers", () => {
  beforeEach(() => {
    mocks.get.mockImplementation((url) =>
      Promise.resolve(
        url === "/api-keys/status/"
          ? { data: { result: { providers: RAW_PROVIDERS } } }
          : { data: { results: [] } },
      ),
    );
  });

  afterEach(() => {
    cleanup();
  });

  it("filters PaLM out in KeysHelper predicates and filterAndSortProviders", () => {
    expect(isVisibleProvider({ provider: "palm" })).toBe(false);
    expect(isVisibleProvider({ provider: "PaLM" })).toBe(false);
    expect(isVisibleProvider({ provider: "openai" })).toBe(true);

    expect(
      filterAndSortProviders(RAW_PROVIDERS, "text", "").map((p) => p.provider),
    ).toEqual(["openai"]);
    expect(filterAndSortProviders(RAW_PROVIDERS, "text", "palm")).toEqual([]);
    expect(
      filterAndSortProviders(RAW_PROVIDERS, "json", "").map((p) => p.provider),
    ).toEqual(["bedrock"]);
  });

  it("strips PaLM from useApiKeysStatus results", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    wrapper.propTypes = { children: PropTypes.node };

    const { result } = renderHook(() => useApiKeysStatus(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.data.map((p) => p.provider)).toEqual([
      "openai",
      "bedrock",
    ]);
    expect(result.current.data.some((p) => /palm/i.test(p.provider))).toBe(
      false,
    );
  });

  it("does not render PaLM in AIProviders, ConfigureKeys, or KeysDrawer", async () => {
    renderProvidersTree(<AIProviders />);
    await waitFor(() =>
      expect(screen.getAllByTestId("provider-card").length).toBeGreaterThan(0),
    );
    expect(screen.getByText("OpenAI")).toBeInTheDocument();
    expect(screen.queryByText(/PaLM/i)).not.toBeInTheDocument();

    cleanup();
    renderProvidersTree(<ConfigureKeys open onClose={vi.fn()} />);
    await waitFor(() =>
      expect(screen.getAllByTestId("provider-card").length).toBeGreaterThan(0),
    );
    expect(screen.getByText("OpenAI")).toBeInTheDocument();
    expect(screen.queryByText(/PaLM/i)).not.toBeInTheDocument();

    cleanup();
    renderProvidersTree(<KeysDrawer open onClose={vi.fn()} />);
    await waitFor(() =>
      expect(screen.getAllByTestId("provider-card").length).toBeGreaterThan(0),
    );
    expect(screen.getByText("OpenAI")).toBeInTheDocument();
    expect(screen.queryByText(/PaLM/i)).not.toBeInTheDocument();
  });
});
