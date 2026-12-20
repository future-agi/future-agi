import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import TriggeredRequestsTab from "../TriggeredRequestsTab";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

// The empty state points at the Test tab only when test calls are available.
describe("Guardrails logs empty state and test calls", () => {
  beforeEach(() => {
    get.mockReset();
    get.mockResolvedValue({ data: { count: 0, results: [] } });
  });

  it("does not offer Open Test when test calls are off", async () => {
    renderPage(
      <TriggeredRequestsTab
        gatewayId="gw-1"
        delegatedPlaygroundAvailable={false}
      />,
    );
    expect(
      await screen.findByText("No request has matched a rule yet"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open Test" })).toBeNull();
    expect(screen.queryByText(/Test tab/)).toBeNull();
  });

  it("offers Open Test when test calls are on", async () => {
    renderPage(
      <TriggeredRequestsTab gatewayId="gw-1" delegatedPlaygroundAvailable />,
    );
    expect(
      await screen.findByRole("button", { name: "Open Test" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Try one from the Test tab/)).toBeInTheDocument();
  });
});
