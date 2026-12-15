import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import { DeploymentsApiProvider } from "../api/DeploymentsApiContext";
import LivePlaygroundPanel from "../detail/LivePlaygroundPanel";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));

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
  http.get.mockImplementation((url) =>
    Promise.resolve({
      data: url.endsWith("/account-pools/models")
        ? models
        : url.endsWith("/account-pools")
          ? pools
          : {},
    }),
  );
}

// Not live: the deployment run is unavailable, a Connected Account test is not.
const deployment = {
  id: "dep-1",
  liveRevision: 2,
  url: "https://agents.example/dep-1",
};
const deploymentsApi = { invokeEndpoint: vi.fn() };

const renderPanel = () =>
  render(
    <DeploymentsApiProvider api={deploymentsApi}>
      <LivePlaygroundPanel deployment={deployment} />
    </DeploymentsApiProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
  mockPools();
  http.post.mockResolvedValue(OK_RUN);
});

describe("Deployment Live Playground: Connected Account test", () => {
  it("keeps the deployment run by default and offers a Connected Account test", async () => {
    renderPanel();
    expect(screen.getByTestId("playground-invoke-btn")).toHaveTextContent(
      "Stream run",
    );
    const user = userEvent.setup();
    await waitFor(() => expect(http.get).toHaveBeenCalled());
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
    // The deployment's trace pane steps aside for a direct model test.
    expect(
      screen.getByTestId("playground-connected-trace-note"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("playground-trace-pane")).toBeNull();
    expect(screen.queryByTestId("playground-unavailable-alert")).toBeNull();
    expect(http.post).not.toHaveBeenCalled();

    await user.type(
      screen.getByRole("textbox", { name: "Playground prompt" }),
      "Say hello",
    );
    await user.click(screen.getByTestId("playground-invoke-btn"));
    expect(await screen.findByTestId("connected-test-reply")).toHaveTextContent(
      "hello from claude",
    );
    expect(screen.getByTestId("connected-test-routed")).toHaveTextContent(
      "Team Claude",
    );
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post.mock.calls[0][0]).toContain("/agentcc/account-pools/test");
    expect(http.post.mock.calls[0][1]).toMatchObject({
      model: "claude-sonnet-4-5",
      provider: "anthropic",
      prompt: "Say hello",
    });
    expect(deploymentsApi.invokeEndpoint).not.toHaveBeenCalled();
  });

  it("points to Connected Accounts when none are connected", async () => {
    mockPools({ accounts: [] }, { models: [] });
    renderPanel();
    expect(await screen.findByText("Connected Accounts →")).toHaveAttribute(
      "href",
      "/dashboard/gateway/accounts",
    );
    expect(screen.getByTestId("playground-unavailable-alert")).toBeTruthy();
  });
});
