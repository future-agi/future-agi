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
    expect(table.getByText("OpenAI")).toBeInTheDocument();
    expect(table.getByText("Anthropic")).toBeInTheDocument();
    // Scope the placeholder check to the empty-provider row's Provider cell.
    const localRow = table.getByText("local-model").closest("tr");
    expect(localRow).not.toBeNull();
    const localCells = within(localRow).getAllByRole("cell");
    expect(localCells[1]).toHaveTextContent(/^(--|—)$/);
  });
});
