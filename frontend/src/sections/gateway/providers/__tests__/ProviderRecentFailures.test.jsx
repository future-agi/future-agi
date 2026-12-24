// The providers read (futureagi/agentcc/views/gateway.py, `providers`) sends
// each provider's figures of the last 24 hours and nothing about the last 5
// minutes, so neither the table nor the phone cards may offer such a figure.
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

import ProviderCards from "../ProviderCards";
import ProviderList from "../ProviderList";
import { buildProviderRows } from "../provider-rows";

vi.mock("ag-grid-react", async () => await import("./grid-mock"));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const CONFIG = {
  providers: {
    openai: {
      display_name: "OpenAI",
      base_url: "https://api.openai.com/v1",
      api_format: "openai",
      models: ["gpt-4o"],
    },
  },
};

// Every key of one entry of the providers read.
const HEALTH = {
  providers: [
    {
      id: "openai",
      name: "openai",
      status: "healthy",
      healthy: true,
      circuit_state: "n/a",
      display_name: "OpenAI",
      base_url: "https://api.openai.com/v1",
      api_format: "openai",
      models: ["gpt-4o"],
      request_count: 40,
      avg_latency: 812.5,
      error_rate: 2.5,
    },
  ],
};

const rows = () => buildProviderRows(CONFIG, null, HEALTH);

function renderUi(ui) {
  return render(
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );
}

describe("Figures of a provider", () => {
  it("the table has a column for each figure the read sends, and no other", () => {
    renderUi(<ProviderList rows={rows()} gatewayId="gw-1" canWrite />);
    expect(
      screen.getAllByRole("columnheader").map((th) => th.textContent),
    ).toEqual([
      "Provider",
      "Status (24 h)",
      "Endpoint",
      "Format",
      "Models",
      "Requests (24 h)",
      "Avg latency",
      "Error rate",
      "",
    ]);
    const cells = screen.getAllByRole("cell").map((td) => td.textContent);
    expect(cells.slice(5, 8)).toEqual(["40", "813 ms", "2.5%"]);
    expect(screen.getByTestId("ag-row")).not.toHaveTextContent("—");
  });

  it("the phone card names no figure it does not have", () => {
    renderUi(
      <ProviderCards
        rows={rows()}
        canWrite
        onOpen={vi.fn()}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    expect(
      screen.getByText("40 requests · 813 ms · 2.5% errors"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Recent failures/)).toBeNull();
  });
});
