import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import TriggeredRequestsTab from "../TriggeredRequestsTab";

const { get, grid } = vi.hoisted(() => ({
  get: vi.fn(),
  grid: { props: null },
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    grid.props = props;
    return <MockAgGrid {...props} />;
  }),
}));

const EARLIER = new Date(2026, 10, 20, 10, 0, 12);
const LAST_YEAR = new Date(2025, 11, 3, 9, 5, 0);

describe("Guardrails > Logs, G2b: the Time column's text value is the ruled format", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 10, 22, 12, 0, 0));
    get.mockReset();
    get.mockResolvedValue({
      data: {
        count: 1,
        results: [
          {
            id: "t1",
            request_id: "req-t1",
            model: "gpt-4o-mini",
            started_at: EARLIER.toISOString(),
            status_code: 403,
            guardrail_triggered: true,
            metadata: {
              guardrail_name: "keyword-blocklist",
              guardrail_action: "blocked",
            },
          },
        ],
      },
    });
  });
  afterEach(() => vi.useRealTimers());

  it("formats the column's valueFormatter (copy, tooltip, export) like the cell, not toLocaleString", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-t1");
    const time = grid.props.columnDefs.find((c) => c.field === "time");
    expect(time.valueFormatter({ value: EARLIER.toISOString() })).toBe(
      "Nov 20, 10:00 AM",
    );
    expect(time.valueFormatter({ value: LAST_YEAR.toISOString() })).toBe(
      "Dec 3, 2025, 09:05 AM",
    );
    expect(time.valueFormatter({ value: null })).toBe("—");
  });
});
