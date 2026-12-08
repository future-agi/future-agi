import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SessionHistory from "./SessionHistory";

vi.mock("../SessionsView/Conversation", () => ({
  default: ({ human, ai }) => (
    <div data-testid="conversation">
      {human}|{ai}
    </div>
  ),
}));

vi.mock("../SessionsView/TraceCardRightSection", () => ({
  default: () => <div data-testid="trace-card-right" />,
}));

describe("session drawer trace list content_unavailable", () => {
  it("marks only the trace whose input/output is the stored preview", () => {
    render(
      <SessionHistory
        traceDetail={[
          {
            trace_id: "t-marked",
            input: "[preview]",
            output: "answer",
            content_unavailable: ["input"],
            system_metrics: {},
          },
          {
            trace_id: "t-full",
            input: "full question",
            output: "full answer",
            system_metrics: {},
          },
        ]}
        loading={false}
        isFetchingNextPage={false}
      />,
    );
    expect(screen.getAllByTestId("conversation")).toHaveLength(2);
    expect(screen.getAllByTestId("content-unavailable-chip")).toHaveLength(1);
    expect(
      screen.getByText("Full content unavailable — preview shown"),
    ).toBeInTheDocument();
  });
});
