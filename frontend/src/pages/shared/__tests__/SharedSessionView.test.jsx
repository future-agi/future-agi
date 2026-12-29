import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import SharedSessionView from "../SharedSessionView";

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: ({ open, traceId, sharedToken }) =>
    open ? (
      <div data-testid="trace-drawer">{`${traceId}:${sharedToken}`}</div>
    ) : null,
}));

const data = {
  session_id: "sess-1",
  project: { id: "p1", name: "Proj" },
  traces: [
    { trace_id: "t1", name: "first", input: "hello", output: "hi" },
    { trace_id: "t2", name: "second", input: "q", output: "a" },
  ],
};

describe("SharedSessionView", () => {
  it("lists traces in order and opens one through the share token", async () => {
    render(<SharedSessionView token="tok" data={data} />);
    const rows = screen.getAllByTestId("shared-session-trace");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("first");
    expect(rows[1]).toHaveTextContent("second");
    await userEvent.click(rows[1]);
    expect(screen.getByTestId("trace-drawer")).toHaveTextContent("t2:tok");
  });

  it("renders an empty state", () => {
    render(<SharedSessionView token="tok" data={{ ...data, traces: [] }} />);
    expect(screen.queryAllByTestId("shared-session-trace")).toHaveLength(0);
    expect(screen.getByText(/no traces/i)).toBeInTheDocument();
  });
});
