import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";

import ConnectorSettingsPage from "../ConnectorSettingsPage";

// Only the list read is replaced: it is the function that reports a partial
// list (`partial: true`), whatever sources it merges. The rest of the module,
// including the real `useConnector` query, stays as shipped.
const mocks = vi.hoisted(() => ({ fetchConnectors: vi.fn() }));

vi.mock(
  "src/sections/falcon-ai/hooks/useFalconAPI",
  async (importOriginal) => ({
    ...(await importOriginal()),
    fetchConnectors: mocks.fetchConnectors,
  }),
);

const ROW = {
  id: "conn-1",
  name: "DeepWiki",
  server_url: "https://mcp.deepwiki.com/mcp",
  transport: "streamable_http",
  auth_type: "none",
  is_verified: true,
};

const unavailable = () =>
  Object.assign(new Error("Service Unavailable"), {
    response: { status: 503, data: { detail: "Service Unavailable" } },
  });

const renderPage = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ConnectorSettingsPage />
    </QueryClientProvider>,
  );

describe("Connector settings — failed or partial list", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows the empty state only when the list loaded completely", async () => {
    mocks.fetchConnectors.mockResolvedValue({ results: [] });

    renderPage();

    // Once in the list and once as the empty block's title.
    expect(await screen.findAllByText("No connectors yet")).toHaveLength(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a load failure, not 'No connectors yet', when the list returns 503", async () => {
    mocks.fetchConnectors.mockRejectedValue(unavailable());

    renderPage();

    expect(
      await screen.findByText("Couldn't load connectors"),
    ).toBeInTheDocument();
    expect(screen.getByText("Failed to load connectors.")).toBeInTheDocument();
    expect(
      screen.getByText("Connectors could not be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No connectors yet")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Add connector" }),
    ).not.toBeInTheDocument();
  });

  it("retries a failed list and then shows the connectors", async () => {
    mocks.fetchConnectors
      .mockRejectedValueOnce(unavailable())
      .mockResolvedValue({ results: [ROW] });

    renderPage();

    const retry = await screen.findAllByRole("button", { name: /Retry/ });
    fireEvent.click(retry[0]);

    expect(await screen.findByText("DeepWiki")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.queryByText("Failed to load connectors."),
      ).not.toBeInTheDocument(),
    );
  });

  it("labels a partial list with no rows instead of showing the empty state", async () => {
    mocks.fetchConnectors.mockResolvedValue({
      status: true,
      results: [],
      partial: true,
      catalogUnsupported: true,
    });

    renderPage();

    expect(
      await screen.findByText(
        "Some connectors could not be loaded, so this list may be incomplete.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Some connectors couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No connectors yet")).not.toBeInTheDocument();
  });

  it("labels a partial list that still has rows", async () => {
    mocks.fetchConnectors.mockResolvedValue({
      status: true,
      results: [ROW],
      partial: true,
    });

    renderPage();

    expect(await screen.findByText("DeepWiki")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Some connectors could not be loaded, so this list may be incomplete.",
      ),
    ).toBeInTheDocument();
  });

  it("does not label a complete list because the catalog endpoint is missing", async () => {
    // catalogUnsupported alone means the catalog source is not deployed; the
    // list from the remaining sources is complete.
    mocks.fetchConnectors.mockResolvedValue({
      status: true,
      results: [ROW],
      partial: false,
      catalogUnsupported: true,
    });

    renderPage();

    expect(await screen.findByText("DeepWiki")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
