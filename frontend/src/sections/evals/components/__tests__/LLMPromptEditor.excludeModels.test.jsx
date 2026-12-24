import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import LLMPromptEditor from "../LLMPromptEditor";

const mockGet = vi.fn();

// Quill does not run in jsdom; keep MessageEditor and ModelSelector real.
vi.mock("../MessageEditorBlock", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/custom-model-dropdown/KeysDrawer", () => ({
  default: () => null,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    develop: {
      modelList: "/model-hub/api/models_list/",
      apiKey: { status: "/model-hub/develops/provider-status/" },
      eval: {
        summaryTemplates: "/eval/summary-templates/",
        summaryTemplate: (id) => `/eval/summary-templates/${id}/`,
      },
    },
    falconAI: { connectors: "/falcon-ai/connectors/" },
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      orgConfig: { active: "/agentcc/org-configs/active/" },
    },
    knowledge: { list: "/knowledge/list/" },
  },
}));

beforeEach(() => {
  mockGet.mockImplementation((url) => {
    if (url === "/api/capabilities/") {
      return Promise.resolve({
        data: {
          features: {
            turing_models: { allowed: true },
            jev_models: { allowed: true },
            falcon_ai: { allowed: true },
          },
        },
      });
    }
    if (url === "/model-hub/develops/provider-status/") {
      return Promise.resolve({ data: { result: { providers: [] } } });
    }
    return Promise.resolve({ data: { results: [] } });
  });
});

afterEach(() => {
  vi.clearAllMocks();
});

function renderEditor(props = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <LLMPromptEditor
        messages={[{ role: "system", content: "" }]}
        onMessagesChange={vi.fn()}
        templateFormat="mustache"
        model="turing_large"
        onModelChange={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );
}

describe("LLMPromptEditor -> MessageEditor -> ModelSelector excludeModels", () => {
  it("hides excluded Turing models when excludeModels is passed", async () => {
    const user = userEvent.setup();
    renderEditor({ excludeModels: ["turing_small", "turing_flash"] });

    await user.click(screen.getByRole("button", { name: /Turing Large/i }));

    await waitFor(() => {
      expect(screen.getAllByText(/Turing Large/i).length).toBeGreaterThan(0);
    });
    expect(screen.queryByText(/Turing Small/i)).toBeNull();
    expect(screen.queryByText(/Turing Flash/i)).toBeNull();
  });

  it("shows Turing Small and Turing Flash when excludeModels is omitted", async () => {
    const user = userEvent.setup();
    renderEditor();

    await user.click(screen.getByRole("button", { name: /Turing Large/i }));

    await waitFor(() => {
      expect(screen.getByText(/Turing Small/i)).toBeInTheDocument();
      expect(screen.getByText(/Turing Flash/i)).toBeInTheDocument();
    });
  });
});
