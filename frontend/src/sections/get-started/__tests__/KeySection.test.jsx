import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { filterAndSortProviders } from "src/components/custom-model-dropdown/KeysHelper";

const mockNavigate = vi.fn();
vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
}));

const mockUseApiKeysStatus = vi.fn();
vi.mock("src/api/model/api-keys", () => ({
  useApiKeysStatus: (...args) => mockUseApiKeysStatus(...args),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: { results: [] } }),
    post: vi.fn().mockResolvedValue({ data: { status: true } }),
  },
  endpoints: {
    settings: {
      customModal: { getCustomModal: "/model-hub/custom-models/" },
    },
    develop: {
      apiKey: {
        create: "/model-hub/api-keys/",
        update: "/model-hub/api-keys/",
      },
    },
  },
}));

vi.mock("src/hooks/use-delete-api-key", () => ({
  useDeleteApiKey: () => ({
    openDeleteModal: false,
    setOpenDeleteModal: vi.fn(),
    handleDeleteApiKey: vi.fn(),
    isDeleting: false,
  }),
  DELETE_MODAL_TYPE: { NORMAL: "normal", CUSTOM: "custom" },
}));

vi.mock("src/sections/develop-detail/Common/ConfigureKeys/KeyCard", () => ({
  default: ({ data }) => (
    <div data-testid={`key-card-${data.provider}`}>
      {data.display_name || data.provider}
      {data.hasKey ? " (saved)" : ""}
    </div>
  ),
}));

vi.mock("src/components/custom-model-dropdown/CustomModalKeyCard", () => ({
  default: () => null,
}));

vi.mock("src/components/custom-model-dropdown/CloudProviderCard", () => ({
  default: () => null,
}));

import KeySection from "../setup-steps/InitialSetupOptions/KeySection";

describe("Get Started KeySection & provider list filtering", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("filters deprecated PaLM from filterAndSortProviders unless a legacy key exists", () => {
    const providers = [
      { provider: "openai", display_name: "OpenAI", type: "text", hasKey: false },
      { provider: "openrouter", display_name: "OpenRouter", type: "text", hasKey: true },
      { provider: "palm", display_name: "PaLM", type: "text", hasKey: false },
    ];
    const filtered = filterAndSortProviders(providers, "text", "");
    expect(filtered.map((p) => p.provider)).toEqual(["openai", "openrouter"]);

    const withLegacyKey = filterAndSortProviders(
      [{ provider: "palm", display_name: "PaLM", type: "text", hasKey: true }],
      "text",
      "",
    );
    expect(withLegacyKey.map((p) => p.provider)).toEqual(["palm"]);
  });

  it("renders OpenRouter as saved and omits deprecated PaLM in KeySection", () => {
    mockUseApiKeysStatus.mockReturnValue({
      isFetching: false,
      data: [
        { provider: "openrouter", display_name: "OpenRouter", type: "text", hasKey: true },
        { provider: "palm", display_name: "PaLM", type: "text", hasKey: false },
        { provider: "openai", display_name: "OpenAI", type: "text", hasKey: false },
      ],
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <KeySection setCurrentLabel={vi.fn()} />
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("key-card-openrouter")).toHaveTextContent(
      "OpenRouter (saved)",
    );
    expect(screen.getByTestId("key-card-openai")).toBeInTheDocument();
    expect(screen.queryByTestId("key-card-palm")).not.toBeInTheDocument();
  });

  it("lets the provider cards grid flow cleanly without a clipping fixed height", () => {
    mockUseApiKeysStatus.mockReturnValue({
      isFetching: false,
      data: [
        { provider: "openai", display_name: "OpenAI", type: "text", hasKey: true },
        { provider: "anthropic", display_name: "Anthropic", type: "text", hasKey: false },
      ],
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <KeySection setCurrentLabel={vi.fn()} />
      </QueryClientProvider>,
    );

    const grid = screen.getByTestId("provider-cards-grid");
    expect(grid).toHaveStyle({
      overflow: "visible",
    });
    expect(grid).not.toHaveStyle({ height: "330px" });
    expect(grid).not.toHaveStyle({ maxHeight: "436px" });
  });
});
