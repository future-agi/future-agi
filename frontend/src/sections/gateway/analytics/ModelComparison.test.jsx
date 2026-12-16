import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import ModelComparison from "./ModelComparison";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));

// The provider IDs of the request-log table's fixture (RequestTable.test.jsx).
vi.mock("./hooks/useAnalyticsModels", () => ({
  useAnalyticsModels: () => ({
    isLoading: false,
    data: {
      models: [
        { model: "gpt-4o-mini", provider: "openai", request_count: 2 },
        { model: "claude", provider: "anthropic", request_count: 1 },
        { model: "local-model", provider: "", request_count: 1 },
      ],
    },
  }),
}));

describe("ModelComparison", () => {
  it("names each model's provider as the provider pages do", () => {
    render(<ModelComparison gatewayId="gw-1" />);

    const table = within(screen.getByRole("table"));
    // The brand name, as the Providers tab names it.
    expect(table.getByText("OpenAI")).toBeInTheDocument();
    expect(table.getByText("Anthropic")).toBeInTheDocument();
    // A row with no provider still shows the placeholder.
    expect(table.getAllByText(/—|--/).length).toBeGreaterThan(0);
  });
});
