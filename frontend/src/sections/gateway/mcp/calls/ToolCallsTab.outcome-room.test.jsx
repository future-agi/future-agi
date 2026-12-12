import React from "react";
import { expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { demoToolCall, renderMcp } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";

const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return {
    AgGridReact: (props) => {
      grid.props = props;
      return <MockAgGrid {...props} />;
    },
  };
});
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: {} }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPTools: () => ({ data: [] }),
}));
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({}),
}));
vi.mock("../hooks/useMCPToolCallFeatures", () => ({
  useMCPToolCallFeatures: () => ({ explorer: true }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({
  useMCPToolCalls: () => ({
    data: {
      pages: [
        {
          results: [
            demoToolCall({
              outcome: "denied",
              error_code: "approval_required",
            }),
          ],
        },
      ],
    },
  }),
}));
vi.mock("./ToolCallDrawer", () => ({ default: () => null }));

it("leaves room in the Outcome column for Held for approval", () => {
  renderMcp(<ToolCallsTab gatewayId="gw-1" />);
  expect(
    screen.getByRole("gridcell", { name: "Held for approval" }),
  ).toBeVisible();
  const outcomeColumn = grid.props.columnDefs.find(
    (col) => col.colId === "outcome",
  );
  // The chip takes about 124 px; the grid adds 16 px of padding on each side.
  expect(outcomeColumn.minWidth).toBeGreaterThanOrEqual(156);
});
