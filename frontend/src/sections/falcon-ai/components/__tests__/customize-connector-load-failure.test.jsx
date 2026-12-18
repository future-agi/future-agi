import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent } from "src/utils/test-utils";

import CustomizePanel from "../CustomizePanel";

const mocks = vi.hoisted(() => ({
  listSkills: vi.fn(),
  fetchConnectors: vi.fn(),
  getConnector: vi.fn(),
  getSkill: vi.fn(),
  deleteConnector: vi.fn(),
  updateConnectorTools: vi.fn(),
  discoverConnectorTools: vi.fn(),
  authenticateConnector: vi.fn(),
  falconAIQueryKeys: {
    connector: (id) => ["falcon-ai", "connector", id],
  },
}));

vi.mock("../../hooks/useFalconAPI", () => mocks);

const ROW = {
  id: "conn-1",
  name: "DeepWiki",
  server_url: "https://mcp.deepwiki.com/mcp",
  transport: "streamable_http",
  auth_type: "none",
  is_active: true,
  is_verified: true,
};

const unavailable = () =>
  Object.assign(new Error("Service Unavailable"), {
    response: { status: 503, data: { detail: "Service Unavailable" } },
  });

const openConnectorsTab = async () => {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <CustomizePanel />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByText("Connectors"));
};

describe("Customize panel — failed or partial connector list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listSkills.mockResolvedValue({ results: [] });
  });

  it("keeps the empty state for a complete, empty list", async () => {
    mocks.fetchConnectors.mockResolvedValue({ results: [] });

    await openConnectorsTab();

    expect(
      await screen.findByText("No connectors added yet"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a load failure, not 'No connectors added yet', on a 503", async () => {
    mocks.fetchConnectors.mockRejectedValue(unavailable());

    await openConnectorsTab();

    expect(
      await screen.findByText("Connectors could not be loaded."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No connectors added yet"),
    ).not.toBeInTheDocument();
  });

  it("retries a failed list and then shows the connectors", async () => {
    mocks.fetchConnectors
      .mockRejectedValueOnce(unavailable())
      .mockResolvedValue({ results: [ROW] });

    await openConnectorsTab();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

    expect(await screen.findByText("DeepWiki")).toBeInTheDocument();
    expect(
      screen.queryByText("Connectors could not be loaded."),
    ).not.toBeInTheDocument();
  });

  it("labels a partial list, with or without rows", async () => {
    mocks.fetchConnectors.mockResolvedValue({
      status: true,
      results: [ROW],
      partial: true,
    });

    await openConnectorsTab();

    expect(await screen.findByText("DeepWiki")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Some connectors could not be loaded, so this list may be incomplete.",
      ),
    ).toBeInTheDocument();
  });

  it("labels an empty partial list instead of saying none exist", async () => {
    mocks.fetchConnectors.mockResolvedValue({
      status: true,
      results: [],
      partial: true,
    });

    await openConnectorsTab();

    expect(
      await screen.findByText(
        "Some connectors could not be loaded, so this list may be incomplete.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No connectors added yet"),
    ).not.toBeInTheDocument();
  });
});
