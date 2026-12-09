/* eslint-disable react/prop-types */
// Get started > Add provider keys: while the provider list is still loading
// the panel shows placeholder cards and "Loading providers…"; when the read
// fails it says so and offers Retry. The panel body is never an empty box.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import KeySection from "../KeySection";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

const STATUS_URL = "/model-hub/develops/provider-status/";

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, delete: vi.fn() },
  endpoints: {
    develop: {
      apiKey: {
        status: "/model-hub/develops/provider-status/",
        delete: (id) => `/model-hub/api-keys/${id}/`,
      },
    },
    settings: {
      customModal: {
        getCustomModal: "/model-hub/custom-models/",
        deleteModel: "/model-hub/custom-models/delete/",
      },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/develop-detail/Common/ConfigureKeys/KeyCard", () => ({
  default: ({ data }) => (
    <div data-testid="provider-card">{data.display_name}</div>
  ),
}));
vi.mock("src/components/custom-model-dropdown/CloudProviderCard", () => ({
  default: ({ provider }) => (
    <div data-testid="provider-card">{provider.display_name}</div>
  ),
}));
vi.mock("src/components/custom-model-dropdown/CustomModalKeyCard", () => ({
  default: () => null,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/gateway/models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15, currentOrganizationId: "org-1" }),
}));

const PROVIDERS = [
  { provider: "openai", display_name: "Openai", type: "text" },
  { provider: "anthropic", display_name: "Anthropic", type: "text" },
];

function renderKeySection() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <KeySection setCurrentLabel={vi.fn()} />
    </QueryClientProvider>,
  );
}

describe("Get started, Add provider keys step: loading and failure", () => {
  beforeEach(() => {
    mocks.get.mockReset();
  });

  it("shows placeholder cards and Loading providers while the list loads", async () => {
    mocks.get.mockImplementation((url) =>
      url === STATUS_URL
        ? new Promise(() => {})
        : Promise.resolve({ data: { results: [] } }),
    );
    renderKeySection();

    expect(await screen.findByText("Loading providers…")).toBeInTheDocument();
    expect(
      screen.getAllByTestId("provider-card-skeleton").length,
    ).toBeGreaterThan(0);
    expect(screen.queryByTestId("provider-card")).toBeNull();
  });

  it("names the failure and loads the cards again on Retry", async () => {
    let fail = true;
    mocks.get.mockImplementation((url) => {
      if (url !== STATUS_URL) return Promise.resolve({ data: { results: [] } });
      if (fail) return Promise.reject(new Error("Network Error"));
      return Promise.resolve({ data: { result: { providers: PROVIDERS } } });
    });
    renderKeySection();

    expect(
      await screen.findByText("Couldn't load providers."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Loading providers…")).toBeNull();

    fail = false;
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));

    await waitFor(() =>
      expect(screen.getAllByTestId("provider-card")).toHaveLength(2),
    );
    expect(screen.queryByText("Couldn't load providers.")).toBeNull();
  });
});
