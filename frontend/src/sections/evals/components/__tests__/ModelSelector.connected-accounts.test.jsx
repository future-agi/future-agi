/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import ModelSelector from "../ModelSelector";

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: { get: (...a) => mockGet(...a), post: (...a) => mockPost(...a) },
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

function mockApis({ connected = true } = {}) {
  mockGet.mockImplementation((url) => {
    if (url === "/api/capabilities/")
      return Promise.resolve({ data: { features: {} } });
    if (url === "/model-hub/api/models_list/") {
      return Promise.resolve({
        data: {
          results: [
            { model_name: "gpt-5.5", providers: "openai", is_available: true },
          ],
          next: null,
          current_page: 1,
        },
      });
    }
    if (url === "/agentcc/account-pools") {
      return Promise.resolve({
        data: connected
          ? {
              accounts: [
                {
                  id: "a1",
                  provider: "xai",
                  label: "Team xAI",
                  status: "active",
                  models: ["grok-4"],
                },
              ],
            }
          : { accounts: [] },
      });
    }
    if (url === "/agentcc/account-pools/models")
      return Promise.resolve({
        data: { object: "list", models: [], data: [] },
      });
    return Promise.resolve({ data: { results: [] } });
  });
}

function renderSelector(props = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ModelSelector model="" onModelChange={vi.fn()} {...props} />
    </QueryClientProvider>,
  );
}

describe("ModelSelector — Connected Accounts", () => {
  it("does not ask for connected accounts until the model menu opens", async () => {
    mockApis();
    renderSelector();
    expect(
      mockGet.mock.calls.some(([u]) =>
        String(u).startsWith("/agentcc/account-pools"),
      ),
    ).toBe(false);
  });

  it("lists connected models in the menu and tests one without changing the eval model", async () => {
    mockApis();
    mockPost.mockResolvedValue({
      data: {
        status: "ok",
        reply: "grok here",
        model: "grok-4",
        latency_ms: 99,
        strategy: "cache_sticky_balanced",
        routed_account: { id: "a1", label: "Team xAI" },
        usage: {},
      },
    });
    const onModelChange = vi.fn();
    renderSelector({ onModelChange });
    const user = userEvent.setup();
    await user.click(screen.getByText("Select model"));
    expect(await screen.findByText("gpt-5.5")).toBeInTheDocument();
    const section = await screen.findByTestId(
      "connected-models-picker-section",
    );
    expect(within(section).getByText("Connected · Pooled")).toBeInTheDocument();

    await user.click(
      within(section).getByTestId("connected-model-option-pool:xai/grok-4"),
    );
    expect(
      await screen.findByTestId("connected-account-test-dialog"),
    ).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("connected-test-run-btn"));
    expect(await screen.findByTestId("connected-test-reply")).toHaveTextContent(
      "grok here",
    );
    expect(onModelChange).not.toHaveBeenCalled();
  });

  it("looks unchanged without connected accounts", async () => {
    mockApis({ connected: false });
    renderSelector();
    await userEvent.setup().click(screen.getByText("Select model"));
    expect(await screen.findByText("gpt-5.5")).toBeInTheDocument();
    expect(
      screen.queryByTestId("connected-models-picker-section"),
    ).not.toBeInTheDocument();
  });
});
