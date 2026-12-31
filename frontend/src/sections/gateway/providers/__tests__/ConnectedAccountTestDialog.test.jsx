import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import ConnectedAccountTestDialog from "../ConnectedAccountTestDialog";
import AccountPoolsPanel from "../AccountPoolsPanel";
import {
  DEFAULT_TEST_PROMPT,
  normalizeConnectedModels,
} from "../hooks/useConnectedAccountModels";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({ default: api }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const OK_RUN = {
  data: {
    status: "ok",
    reply: "pong from pool",
    model: "gpt-5",
    latency_ms: 318,
    cache_read_tokens: 1024,
    sticky_account_hit: true,
    strategy: "cache_sticky_balanced",
    routed_account: {
      id: "a1",
      label: "Prod OpenAI",
      key_fingerprint: "sk-...9f2a",
    },
    usage: { prompt_tokens: 1200, completion_tokens: 4, total_tokens: 1204 },
  },
};

const MODELS = normalizeConnectedModels({
  models: [
    { id: "gpt-5", provider: "openai", account_count: 2 },
    { id: "gpt-5-mini", provider: "openai", account_count: 1 },
  ],
});

describe("ConnectedAccountTestDialog", () => {
  beforeEach(() => vi.clearAllMocks());

  it("prefills the prompt, never auto-sends, and shows the routed result on Run Test", async () => {
    api.post.mockResolvedValue(OK_RUN);
    render(
      <ConnectedAccountTestDialog
        open
        onClose={vi.fn()}
        models={MODELS}
        initialModelKey="pool:openai/gpt-5-mini"
        account={{ id: "a1", label: "Prod OpenAI" }}
      />,
    );
    const dialog = await screen.findByTestId("connected-account-test-dialog");
    expect(within(dialog).getByText("Test Prod OpenAI")).toBeInTheDocument();
    expect(screen.getByTestId("connected-test-prompt")).toHaveValue(
      DEFAULT_TEST_PROMPT,
    );
    expect(screen.getByTestId("connected-test-model-select")).toHaveValue(
      "pool:openai/gpt-5-mini",
    );
    expect(api.post).not.toHaveBeenCalled();

    const user = userEvent.setup();
    const prompt = screen.getByTestId("connected-test-prompt");
    await user.clear(prompt);
    await user.type(prompt, "ping");
    await user.click(screen.getByTestId("connected-test-run-btn"));

    expect(await screen.findByTestId("connected-test-reply")).toHaveTextContent(
      "pong from pool",
    );
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(api.post.mock.calls[0][1]).toMatchObject({
      model: "gpt-5-mini",
      provider: "openai",
      prompt: "ping",
      account_id: "a1",
    });
    expect(screen.getByTestId("connected-test-routed")).toHaveTextContent(
      "Prod OpenAI · sk-...9f2a",
    );
    expect(screen.getByTestId("connected-test-latency")).toHaveTextContent(
      "318 ms",
    );
    expect(screen.getByTestId("connected-test-cache")).toHaveTextContent(
      "1024 tok · sticky hit",
    );

    const link = screen.getByTestId("connected-test-open-playground");
    expect(link.getAttribute("href")).toContain(
      "connectedModel=pool%3Aopenai%2Fgpt-5-mini",
    );
  });

  it("explains, without a fake reply, when the gateway can't run tests yet", async () => {
    api.post.mockRejectedValue({ statusCode: 404 });
    render(
      <ConnectedAccountTestDialog open onClose={vi.fn()} models={MODELS} />,
    );
    await userEvent
      .setup()
      .click(await screen.findByTestId("connected-test-run-btn"));
    expect(await screen.findByTestId("connected-test-error")).toHaveTextContent(
      /can't run Connected Account tests yet/,
    );
    expect(
      screen.queryByTestId("connected-test-reply"),
    ).not.toBeInTheDocument();
  });

  it("says so when an account lists no models", async () => {
    render(
      <ConnectedAccountTestDialog
        open
        onClose={vi.fn()}
        models={[]}
        account={{ id: "a9", label: "Empty" }}
      />,
    );
    expect(
      await screen.findByTestId("connected-test-no-models"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("connected-test-run-btn")).toBeDisabled();
  });
});

describe("AccountPoolsPanel Test actions", () => {
  beforeEach(() => vi.clearAllMocks());

  function setup() {
    api.get.mockImplementation((url) =>
      Promise.resolve({
        data: url.endsWith("/models")
          ? { models: [{ id: "gpt-5", provider: "openai", account_count: 1 }] }
          : {
              accounts: [
                {
                  id: "a1",
                  provider: "openai",
                  label: "Prod OpenAI",
                  scope: "workspace_pool",
                  status: "active",
                  key_fingerprint: "sk-...9f2a",
                  models: ["gpt-5", "gpt-5-mini"],
                  quota: {},
                },
                {
                  id: "a3",
                  provider: "openai",
                  label: "Paused OpenAI",
                  scope: "personal",
                  status: "active",
                  paused: true,
                  models: ["gpt-5"],
                  quota: {},
                },
                {
                  id: "a4",
                  provider: "openai",
                  label: "Signed-out OpenAI",
                  scope: "personal",
                  status: "reauth_required",
                  models: ["gpt-5"],
                  quota: {},
                },
              ],
              policy: { strategy: "cache_sticky_balanced" },
              health: { total_accounts: 2 },
            },
      }),
    );
    api.post.mockResolvedValue(OK_RUN);
    return render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <AccountPoolsPanel canEdit />
      </QueryClientProvider>,
    );
  }

  it("opens a pinned Quick Test from an account row with that account's models", async () => {
    setup();
    await screen.findByText("Prod OpenAI");
    expect(screen.getByTestId("pool-test-btn-a3")).toBeDisabled();
    expect(screen.getByTestId("pool-test-btn-a4")).toBeDisabled();
    const user = userEvent.setup();
    await user.click(screen.getByTestId("pool-test-btn-a1"));
    const dialog = await screen.findByTestId("connected-account-test-dialog");
    expect(within(dialog).getByText("Test Prod OpenAI")).toBeInTheDocument();
    expect(screen.getByTestId("connected-test-model-select")).toHaveValue(
      "pool:openai/gpt-5",
    );
    expect(api.post).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("connected-test-run-btn"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][1]).toMatchObject({
      account_id: "a1",
      model: "gpt-5",
    });
  });

  describe.skip("once the panel has a Test button per provider", () => {
    it("tests a provider's pool (unpinned) from its Quick Connect card", async () => {
      setup();
      await screen.findByText("Prod OpenAI");
      await userEvent
        .setup()
        .click(screen.getByTestId("pool-provider-test-btn-openai"));
      const dialog = await screen.findByTestId("connected-account-test-dialog");
      expect(
        within(dialog).getByText("Test a Connected Account"),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/Connect .* account/i, { selector: "h2" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("pool-provider-test-btn-anthropic"),
      ).not.toBeInTheDocument();
    });
  });
});
