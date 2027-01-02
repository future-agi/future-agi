/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import ModelSelector from "../ModelSelector";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { get: (...a) => mockGet(...a), post: vi.fn() },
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
vi.mock("src/components/custom-model-dropdown/KeysDrawer", () => ({
  default: () => null,
}));

function mockApis() {
  mockGet.mockImplementation((url, config) => {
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
    if (url === "/model-hub/api/models_list/") {
      if (config?.params?.model_type === "decision") {
        return Promise.resolve({ data: { results: [] } });
      }
      return Promise.resolve({
        data: {
          results: [
            {
              model_name: "gpt-5.4",
              providers: "openai",
              is_available: true,
              supports_reasoning: true,
              reasoning_levels: [
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
              ],
            },
            {
              model_name: "claude-opus-4-6",
              providers: "anthropic",
              is_available: true,
              credential_mode: "managed",
              payer: "future_agi_credits",
              supports_reasoning: true,
              reasoning_levels: ["low", "medium", "high", "max"],
            },
            {
              model_name: "turing_large_xl",
              providers: "turing",
              is_available: false,
            },
          ],
          next: null,
          current_page: 1,
        },
      });
    }
    if (url === "/model-hub/develops/provider-status/") {
      return Promise.resolve({
        data: { result: { providers: [{ provider: "typesafe", has_key: true }] } },
      });
    }
    return Promise.resolve({ data: { results: [] } });
  });
}

function renderSelector(props = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ModelSelector model="" onModelChange={vi.fn()} {...props} />
    </QueryClientProvider>,
  );
}

describe("ModelSelector Option A unified picker guarantees", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApis();
  });

  it("removes ConnectedModelsPickerSection Test rows and strips turing_large_xl", async () => {
    const user = userEvent.setup();
    renderSelector();

    await user.click(screen.getByText("Select model"));
    expect(await screen.findByText("gpt-5.4")).toBeInTheDocument();
    expect(
      screen.queryByTestId("connected-models-picker-section"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("turing_large_xl")).not.toBeInTheDocument();
    expect(screen.getByText("Future AGI credits")).toBeInTheDocument();
  });

  it("filters cleanly via Inline Provider Chips in a single scroll container", async () => {
    const user = userEvent.setup();
    renderSelector();

    await user.click(screen.getByText("Select model"));
    expect(await screen.findByText("gpt-5.4")).toBeInTheDocument();

    const chipsBar = screen.getByTestId("provider-chips-bar");
    expect(
      within(chipsBar).getByTestId("provider-chip-future_agi"),
    ).toBeInTheDocument();
    expect(
      within(chipsBar).getByTestId("provider-chip-openai"),
    ).toBeInTheDocument();
    expect(
      within(chipsBar).getByTestId("provider-chip-anthropic"),
    ).toBeInTheDocument();

    await user.click(within(chipsBar).getByTestId("provider-chip-anthropic"));
    expect(screen.getByText("claude-opus-4-6")).toBeInTheDocument();
    expect(screen.queryByText("gpt-5.4")).not.toBeInTheDocument();
    expect(screen.queryByText("Turing Large")).not.toBeInTheDocument();

    await user.click(within(chipsBar).getByTestId("provider-chip-future_agi"));
    expect(screen.getByText("Turing Large")).toBeInTheDocument();
    expect(screen.queryByText("claude-opus-4-6")).not.toBeInTheDocument();
  });

  it("renders inline ThinkingLevelPill for reasoning models and hides it for Turing", async () => {
    const user = userEvent.setup();
    const onReasoningEffortChange = vi.fn();
    const { rerender } = renderSelector({
      model: "claude-opus-4-6",
      reasoningEffort: "high",
      onReasoningEffortChange,
    });

    const pill = screen.getByTestId("thinking-level-pill");
    expect(pill).toHaveTextContent("Thinking: High");
    await user.click(pill);
    expect(screen.getByTestId("thinking-level-option-max")).toBeInTheDocument();
    await user.click(screen.getByTestId("thinking-level-option-auto"));
    expect(onReasoningEffortChange).toHaveBeenCalledWith(null);

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={qc}>
        <ModelSelector
          model="turing_large"
          onModelChange={vi.fn()}
          reasoningEffort={null}
          onReasoningEffortChange={onReasoningEffortChange}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("thinking-level-pill")).not.toBeInTheDocument();
  });
});
