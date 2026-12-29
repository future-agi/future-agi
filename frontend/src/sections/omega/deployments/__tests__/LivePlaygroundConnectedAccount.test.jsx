import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import { DeploymentsApiProvider } from "../api/DeploymentsApiContext";
import LivePlaygroundPanel from "../detail/LivePlaygroundPanel";

// The Connected Account test posts to /agentcc/account-pools/test and reads
// /agentcc/account-pools/models. The backend routes neither yet
// (futureagi/agentcc/urls_account_pools.py), so every run would fail. The
// panel offers that test again only together with those routes; update this
// file in the same change.
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));

const ACCOUNT_POOLS = /\/agentcc\/account-pools/;
const accountPoolCalls = () =>
  [...http.get.mock.calls, ...http.post.mock.calls].filter(([url]) =>
    ACCOUNT_POOLS.test(String(url)),
  );

const deploymentsApi = { invokeEndpoint: vi.fn() };

const renderPanel = (deployment) =>
  render(
    <DeploymentsApiProvider api={deploymentsApi}>
      <LivePlaygroundPanel deployment={deployment} />
    </DeploymentsApiProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
  http.get.mockResolvedValue({
    data: {
      accounts: [
        {
          id: "a1",
          provider: "openai",
          label: "Prod OpenAI",
          status: "active",
          models: ["gpt-5"],
        },
      ],
    },
  });
  http.post.mockResolvedValue({ data: { status: "ok", reply: "hi" } });
  deploymentsApi.invokeEndpoint.mockResolvedValue({
    runId: "run-1",
    output: "hello from the deployment",
  });
});

describe("Deployment Live Playground: only routes the backend serves", () => {
  it("does not offer a Connected Account test while the deployment is not live", async () => {
    renderPanel({ id: "dep-1", liveRevision: 2 });

    expect(
      screen.getByTestId("playground-unavailable-alert"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("playground-invoke-btn")).toBeDisabled();
    expect(
      screen.queryByRole("combobox", { name: "Test with Connected Account" }),
    ).toBeNull();
    expect(screen.queryByTestId("playground-connected-select")).toBeNull();
    expect(screen.queryByText("Connected Accounts →")).toBeNull();
    // Let any mount-time queries settle before checking the requests.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(accountPoolCalls()).toEqual([]);
  });

  it("runs the live deployment and calls no Connected Account route", async () => {
    renderPanel({ id: "dep-1", status: "live", liveRevision: 2 });
    const user = userEvent.setup();

    await user.type(
      screen.getByRole("textbox", { name: "Playground prompt" }),
      "Say hello",
    );
    await user.click(screen.getByTestId("playground-invoke-btn"));

    await waitFor(() =>
      expect(screen.getByTestId("playground-output")).toHaveTextContent(
        "hello from the deployment",
      ),
    );
    expect(deploymentsApi.invokeEndpoint).toHaveBeenCalledTimes(1);
    expect(deploymentsApi.invokeEndpoint).toHaveBeenCalledWith("dep-1", {
      input: "Say hello",
      prompt: "Say hello",
      lane: "stable",
    });
    expect(screen.queryByTestId("playground-connected-select")).toBeNull();
    expect(accountPoolCalls()).toEqual([]);
  });
});
