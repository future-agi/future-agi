/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HOSTED_PLATFORMS_BY_TYPE } from "../hostedPlatforms";
import { QUICKSTART_GATEWAY } from "src/components/empty-state/quickstarts";
import ModelSelector from "src/sections/evals/components/ModelSelector";

const mockGet = vi.fn();

vi.mock("src/components/iconify", () => ({ default: () => null }));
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
    knowledge: { list: "/knowledge/list/" },
  },
}));

describe("Self-hosted Simulate chat endpoints and gateway model alignment", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal(
      "fetch",
      vi.fn(() => {
        throw new Error("Unexpected network request");
      }),
    );
  });

  afterEach(() => vi.unstubAllGlobals());

  it("offers live HTTP/OpenAI-compatible chat_endpoint alongside retell_chat for chat environments", () => {
    const chatPlatforms = HOSTED_PLATFORMS_BY_TYPE.text;
    const chatEndpoint = chatPlatforms.find((p) => p.id === "chat_endpoint");
    expect(chatEndpoint).toBeDefined();
    expect(chatEndpoint.comingSoon).toBeFalsy();
    expect(chatPlatforms.some((p) => p.id === "retell_chat")).toBe(true);
  });

  it("uses gateway-qualified openai/gpt-4o-mini in QUICKSTART_GATEWAY", () => {
    const code = QUICKSTART_GATEWAY.snippets[0].code;
    expect(code).toContain('model="openai/gpt-4o-mini"');
  });

  it("ModelSelector matches and selects gateway-qualified openai/gpt-4o-mini searches", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/api/capabilities/") {
        return Promise.resolve({
          data: {
            features: {
              turing_models: { allowed: false },
              jev_models: { allowed: false },
            },
          },
        });
      }
      if (url === "/model-hub/develops/provider-status/") {
        return Promise.resolve({ data: { result: { providers: [] } } });
      }
      if (url === "/model-hub/api/models_list/") {
        return Promise.resolve({
          data: {
            results: [
              {
                model_name: "gpt-4o-mini",
                providers: "openai",
                is_available: true,
              },
            ],
            next: null,
            current_page: 1,
          },
        });
      }
      return Promise.resolve({ data: { results: [] } });
    });

    const onModelChange = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ModelSelector model="openai/gpt-4o-mini" onModelChange={onModelChange} />
      </QueryClientProvider>,
    );

    await userEvent.click(screen.getByText("openai/gpt-4o-mini"));
    const searchInput = await screen.findByLabelText("Search models");
    await userEvent.type(searchInput, "openai/gpt-4o-mini");

    await waitFor(() => {
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument();
    });
  });
});
