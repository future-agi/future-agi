/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render as rtlRender } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import ConnectedModelsPickerSection from "../ConnectedModelsPickerSection";
import ShowModelDropdown from "src/components/custom-model-dropdown/ShowModelDropdown";
import PlaygroundHandoff from "src/sections/gateway/playground/PlaygroundHandoff";
import LivePlaygroundPanel from "src/sections/omega/deployments/detail/LivePlaygroundPanel";
import CustomModelSelectionPopover from "src/sections/develop-detail/Common/CustomModelSelection/CustomModelSelectionPopover";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: api,
  endpoints: { develop: { runPrompt: {} } },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const POOLS = {
  accounts: [
    {
      id: "a1",
      provider: "openai",
      label: "Prod OpenAI",
      status: "active",
      models: ["gpt-5"],
    },
    {
      id: "a2",
      provider: "anthropic",
      label: "Team Claude",
      status: "active",
      models: ["claude-sonnet-4-5"],
    },
  ],
  policy: { strategy: "cache_sticky_balanced" },
};
const MODELS = {
  models: [{ id: "gpt-5", provider: "openai", account_count: 2 }],
};
const OK_RUN = {
  data: {
    status: "ok",
    reply: "hello from claude",
    model: "claude-sonnet-4-5",
    latency_ms: 240,
    cache_read_tokens: 0,
    strategy: "cache_sticky_balanced",
    routed_account: {
      id: "a2",
      label: "Team Claude",
      key_fingerprint: "sk-...9f2a",
    },
    usage: { prompt_tokens: 9, completion_tokens: 4, total_tokens: 13 },
  },
};

function mockPools(pools = POOLS, models = MODELS) {
  api.get.mockImplementation((url) =>
    Promise.resolve({
      data: url.endsWith("/account-pools/models")
        ? models
        : url.endsWith("/account-pools")
          ? pools
          : {},
    }),
  );
}

const client = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });
const withQuery = (ui) => (
  <QueryClientProvider client={client()}>{ui}</QueryClientProvider>
);

beforeEach(() => {
  vi.clearAllMocks();
  mockPools();
  api.post.mockResolvedValue(OK_RUN);
});

describe("ConnectedModelsPickerSection", () => {
  it("lists connected models with the pooled badge and Manage link, and opens a test on click", async () => {
    const onTest = vi.fn();
    render(withQuery(<ConnectedModelsPickerSection onTest={onTest} />));
    const section = await screen.findByTestId(
      "connected-models-picker-section",
    );
    expect(within(section).getByText("Connected Accounts")).toBeInTheDocument();
    expect(within(section).getByText("Connected · Pooled")).toBeInTheDocument();
    expect(within(section).getByText("Manage →").closest("a")).toHaveAttribute(
      "href",
      "/dashboard/gateway/accounts",
    );
    await userEvent
      .setup()
      .click(
        screen.getByTestId(
          "connected-model-option-pool:anthropic/claude-sonnet-4-5",
        ),
      );
    expect(onTest).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "pool:anthropic/claude-sonnet-4-5",
        modelId: "claude-sonnet-4-5",
      }),
      expect.any(Array),
    );
    expect(api.post).not.toHaveBeenCalled();
  });

  it("filters by search and renders nothing without connected models", async () => {
    const { unmount } = render(
      withQuery(<ConnectedModelsPickerSection search="claude" />),
    );
    await screen.findByTestId("connected-models-picker-section");
    expect(
      screen.queryByTestId("connected-model-option-pool:openai/gpt-5"),
    ).not.toBeInTheDocument();
    unmount();
    mockPools({ accounts: [] }, { models: [] });
    render(withQuery(<ConnectedModelsPickerSection />));
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(
      screen.queryByTestId("connected-models-picker-section"),
    ).not.toBeInTheDocument();
  });

  it("does not fetch while the picker is closed", () => {
    render(withQuery(<ConnectedModelsPickerSection enabled={false} />));
    expect(api.get).not.toHaveBeenCalled();
  });
});

describe("Shared model dropdown (Prompt Workbench, Agent Playground, Develop)", () => {
  function renderDropdown(props) {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    anchor.getBoundingClientRect = () => ({
      bottom: 40,
      top: 0,
      left: 0,
      right: 400,
      width: 400,
      height: 32,
    });
    return render(
      withQuery(
        <ShowModelDropdown
          ref={{ current: anchor }}
          open
          onClose={vi.fn()}
          options={[
            {
              modelName: "gpt-4o",
              providers: "openai",
              isAvailable: true,
              logoUrl: "",
              type: "chat",
            },
          ]}
          value="gpt-4o"
          onChange={vi.fn()}
          modelType="llm"
          setSearchQuery={vi.fn()}
          fetchNextPage={vi.fn()}
          {...props}
        />,
      ),
    );
  }

  it("shows the Connected Accounts group and hands a row to the test host", async () => {
    const onTestConnectedModel = vi.fn();
    renderDropdown({ onTestConnectedModel });
    await userEvent
      .setup()
      .click(
        await screen.findByTestId("connected-model-option-pool:openai/gpt-5"),
      );
    expect(onTestConnectedModel).toHaveBeenCalledWith(
      expect.objectContaining({ modelId: "gpt-5" }),
      expect.any(Array),
    );
  });

  it("stays unchanged for voice models and when no test host is wired", async () => {
    renderDropdown({ onTestConnectedModel: vi.fn(), modelType: "tts" });
    renderDropdown({});
    expect(await screen.findAllByText("gpt-4o")).not.toHaveLength(0);
    expect(
      screen.queryByTestId("connected-models-picker-section"),
    ).not.toBeInTheDocument();
    expect(api.get).not.toHaveBeenCalled();
  });
});

describe("Develop CustomModelSelection popover", () => {
  it("offers Connected Accounts above the catalog and hands a row to the test host", async () => {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    const onTestConnectedModel = vi.fn();
    const handleClose = vi.fn();
    render(
      withQuery(
        <CustomModelSelectionPopover
          isOpen
          setIsOpen={vi.fn()}
          handleClose={handleClose}
          anchorEl={{ current: anchor }}
          options={[]}
          search=""
          setSearch={vi.fn()}
          fetchNextPage={vi.fn()}
          onTestConnectedModel={onTestConnectedModel}
        />,
      ),
    );
    await userEvent
      .setup()
      .click(
        await screen.findByTestId("connected-model-option-pool:openai/gpt-5"),
      );
    expect(handleClose).toHaveBeenCalled();
    expect(onTestConnectedModel).toHaveBeenCalledWith(
      expect.objectContaining({ modelId: "gpt-5" }),
      expect.any(Array),
    );
  });
});

describe("Gateway Playground ?connectedModel=", () => {
  function renderAt(url) {
    return rtlRender(
      <QueryClientProvider client={client()}>
        <ThemeProvider theme={createTheme()}>
          <MemoryRouter initialEntries={[url]}>
            <Routes>
              <Route
                path="/dashboard/gateway/playground"
                element={<PlaygroundHandoff />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
  }

  it("opens the Connected Accounts playground on the linked model and runs only on click", async () => {
    renderAt(
      "/dashboard/gateway/playground?connectedModel=pool%3Aanthropic%2Fclaude-sonnet-4-5&prompt=hello",
    );
    expect(
      await screen.findByTestId("connected-account-playground"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.getByTestId("connected-playground-model-select"),
      ).toHaveValue("pool:anthropic/claude-sonnet-4-5"),
    );
    expect(screen.getByTestId("connected-playground-prompt")).toHaveValue(
      "hello",
    );
    expect(api.post).not.toHaveBeenCalled();
    await userEvent
      .setup()
      .click(screen.getByTestId("connected-playground-run-btn"));
    expect(await screen.findByTestId("connected-test-reply")).toHaveTextContent(
      "hello from claude",
    );
    expect(api.post.mock.calls[0][1]).toMatchObject({
      model: "claude-sonnet-4-5",
      provider: "anthropic",
      prompt: "hello",
    });
  });

  it("keeps an unlisted model from the link selectable and says it isn't listed", async () => {
    renderAt(
      "/dashboard/gateway/playground?connectedModel=pool%3Axai%2Fgrok-4",
    );
    expect(
      await screen.findByTestId("connected-playground-unlisted"),
    ).toHaveTextContent("grok-4");
  });
});

describe("Omega Deployments Live Playground", () => {
  const deployment = {
    id: "dep-1",
    liveRevision: 2,
    url: "https://agents.example/dep-1",
  };

  it("keeps the deployment run by default and offers Connected Accounts as an option", async () => {
    render(withQuery(<LivePlaygroundPanel deployment={deployment} />));
    expect(screen.getByTestId("playground-invoke-btn")).toHaveTextContent(
      "Stream run",
    );
    const user = userEvent.setup();
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    await user.click(
      screen.getByRole("combobox", { name: "Test with Connected Account" }),
    );
    await user.click(
      await screen.findByRole("option", { name: "claude-sonnet-4-5" }),
    );
    expect(screen.getByTestId("playground-connected-note")).toHaveTextContent(
      /tools and memory aren't part of this run/,
    );
    expect(screen.getByTestId("playground-invoke-btn")).toHaveTextContent(
      "Run test",
    );
    // The simulated deployment trace pane steps aside for a direct test.
    expect(
      screen.getByTestId("playground-connected-trace-note"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("playground-trace-pane")).not.toBeVisible();
    expect(api.post).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("playground-invoke-btn"));
    expect(await screen.findByTestId("connected-test-reply")).toHaveTextContent(
      "hello from claude",
    );
    expect(screen.getByTestId("connected-test-routed")).toHaveTextContent(
      "Team Claude",
    );
    expect(api.post.mock.calls[0][1]).toMatchObject({
      model: "claude-sonnet-4-5",
      provider: "anthropic",
    });
  });

  it("points to Connected Accounts when none are connected", async () => {
    mockPools({ accounts: [] }, { models: [] });
    render(withQuery(<LivePlaygroundPanel deployment={deployment} />));
    expect(await screen.findByText("Connected Accounts →")).toHaveAttribute(
      "href",
      "/dashboard/gateway/accounts",
    );
  });
});
